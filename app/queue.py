"""SQLite-backed print job queue with msgId deduplication, v2/v3 FIFO claiming, manual duplex, recovery, and cleanup."""

from __future__ import annotations

import shutil
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from app.models import JobStatus, PrintJob, utc_now_iso


_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS print_jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    msg_id TEXT NOT NULL UNIQUE,
    sender_staff_id TEXT NOT NULL,
    file_name TEXT NOT NULL,
    file_ext TEXT NOT NULL,
    file_size INTEGER NOT NULL DEFAULT 0,
    page_count INTEGER NOT NULL DEFAULT 0,
    orientation TEXT NOT NULL DEFAULT 'unknown',
    printer_id TEXT NOT NULL,
    printer_name TEXT NOT NULL,
    status TEXT NOT NULL,
    download_code TEXT NOT NULL DEFAULT '',
    source_path TEXT,
    converted_path TEXT,
    error_message TEXT,
    backend_record_path TEXT,
    card_out_track_id TEXT,
    selection_expires_at TEXT,
    queued_at TEXT,
    color_mode TEXT NOT NULL DEFAULT 'bw',
    duplex TEXT NOT NULL DEFAULT 'duplex',
    effective_color TEXT NOT NULL DEFAULT 'bw',
    color_fallback INTEGER NOT NULL DEFAULT 0,
    duplex_phase TEXT NOT NULL DEFAULT 'none',
    flip_remind_at TEXT,
    flip_expires_at TEXT,
    flip_reminded INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    completed_at TEXT,
    cleanup_at TEXT,
    cleaned_up INTEGER NOT NULL DEFAULT 0
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_print_jobs_msg_id ON print_jobs(msg_id);
CREATE INDEX IF NOT EXISTS idx_print_jobs_status ON print_jobs(status);
CREATE INDEX IF NOT EXISTS idx_print_jobs_cleanup ON print_jobs(cleaned_up, cleanup_at);
"""

_MIGRATION_COLUMNS: tuple[tuple[str, str], ...] = (
    ("card_out_track_id", "TEXT"),
    ("selection_expires_at", "TEXT"),
    ("queued_at", "TEXT"),
    ("color_mode", "TEXT NOT NULL DEFAULT 'bw'"),
    ("duplex", "TEXT NOT NULL DEFAULT 'duplex'"),
    ("effective_color", "TEXT NOT NULL DEFAULT 'bw'"),
    ("color_fallback", "INTEGER NOT NULL DEFAULT 0"),
    ("duplex_phase", "TEXT NOT NULL DEFAULT 'none'"),
    ("flip_remind_at", "TEXT"),
    ("flip_expires_at", "TEXT"),
    ("flip_reminded", "INTEGER NOT NULL DEFAULT 0"),
)

_EXTRA_INDEXES_SQL = """
CREATE INDEX IF NOT EXISTS idx_print_jobs_card_out_track_id ON print_jobs(card_out_track_id);
CREATE INDEX IF NOT EXISTS idx_print_jobs_printer_queue ON print_jobs(printer_id, status, queued_at, id);
CREATE INDEX IF NOT EXISTS idx_print_jobs_selection_exp ON print_jobs(status, selection_expires_at);
CREATE INDEX IF NOT EXISTS idx_print_jobs_flip_exp ON print_jobs(status, flip_expires_at);
CREATE INDEX IF NOT EXISTS idx_print_jobs_flip_remind ON print_jobs(status, flip_reminded, flip_remind_at);
"""


def _normalize_now(now: Optional[datetime] = None) -> datetime:
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    return current


class JobQueue:
    """Persistent SQLite job store managing print job state transitions and FIFO claims."""

    def __init__(self, db_path: Path, work_dir: Optional[Path] = None) -> None:
        self.db_path = Path(db_path)
        self.work_dir = Path(work_dir) if work_dir else self.db_path.parent
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self, *, isolation_level: Optional[str] = "") -> sqlite3.Connection:
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=30.0,
            isolation_level=isolation_level,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(_SCHEMA_SQL)
            existing_cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(print_jobs)").fetchall()
            }
            for col_name, col_def in _MIGRATION_COLUMNS:
                if col_name not in existing_cols:
                    conn.execute(
                        f"ALTER TABLE print_jobs ADD COLUMN {col_name} {col_def}"
                    )
            conn.executescript(_EXTRA_INDEXES_SQL)

    @staticmethod
    def _row_to_job(row: sqlite3.Row) -> PrintJob:
        keys = set(row.keys())
        return PrintJob(
            id=int(row["id"]),
            msg_id=str(row["msg_id"]),
            sender_staff_id=str(row["sender_staff_id"]),
            file_name=str(row["file_name"]),
            file_ext=str(row["file_ext"]),
            file_size=int(row["file_size"]),
            page_count=int(row["page_count"]),
            orientation=str(row["orientation"]),
            printer_id=str(row["printer_id"]),
            printer_name=str(row["printer_name"]),
            status=JobStatus(row["status"]),
            download_code=str(row["download_code"] or ""),
            source_path=row["source_path"],
            converted_path=row["converted_path"],
            error_message=row["error_message"],
            backend_record_path=row["backend_record_path"],
            card_out_track_id=row["card_out_track_id"] if "card_out_track_id" in keys else None,
            selection_expires_at=row["selection_expires_at"] if "selection_expires_at" in keys else None,
            queued_at=row["queued_at"] if "queued_at" in keys else None,
            color_mode=str(row["color_mode"] or "bw") if "color_mode" in keys else "bw",
            duplex=str(row["duplex"] or "duplex") if "duplex" in keys else "duplex",
            effective_color=str(row["effective_color"] or "bw") if "effective_color" in keys else "bw",
            color_fallback=bool(row["color_fallback"]) if "color_fallback" in keys else False,
            duplex_phase=str(row["duplex_phase"] or "none") if "duplex_phase" in keys else "none",
            flip_remind_at=row["flip_remind_at"] if "flip_remind_at" in keys else None,
            flip_expires_at=row["flip_expires_at"] if "flip_expires_at" in keys else None,
            flip_reminded=bool(row["flip_reminded"]) if "flip_reminded" in keys else False,
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
            completed_at=row["completed_at"],
            cleanup_at=row["cleanup_at"],
            cleaned_up=bool(row["cleaned_up"]),
        )

    def create_if_absent(
        self,
        *,
        msg_id: str,
        sender_staff_id: str,
        file_name: str,
        file_ext: str,
        printer_id: str,
        printer_name: str,
        download_code: str = "",
        file_size: int = 0,
        color_mode: str = "bw",
        duplex: str = "duplex",
    ) -> tuple[PrintJob, bool]:
        """Insert a new 'received' job unless msg_id already exists.

        Defaults (v3): color_mode='bw', duplex='duplex'.
        Returns (job, created). If msg_id already exists, returns (existing_job, False).
        """
        now = utc_now_iso()
        with self._connect() as conn:
            try:
                cur = conn.execute(
                    """
                    INSERT INTO print_jobs (
                        msg_id, sender_staff_id, file_name, file_ext, file_size,
                        page_count, orientation, printer_id, printer_name,
                        status, download_code, color_mode, duplex, effective_color,
                        color_fallback, duplex_phase, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, 0, 'unknown', ?, ?, ?, ?, ?, ?, ?, 0, 'none', ?, ?)
                    """,
                    (
                        msg_id,
                        sender_staff_id,
                        file_name,
                        file_ext,
                        file_size,
                        printer_id,
                        printer_name,
                        JobStatus.RECEIVED.value,
                        download_code,
                        color_mode,
                        duplex,
                        color_mode,
                        now,
                        now,
                    ),
                )
                row = conn.execute(
                    "SELECT * FROM print_jobs WHERE id = ?", (cur.lastrowid,)
                ).fetchone()
                return self._row_to_job(row), True
            except sqlite3.IntegrityError:
                row = conn.execute(
                    "SELECT * FROM print_jobs WHERE msg_id = ?", (msg_id,)
                ).fetchone()
                if row is None:
                    raise
                return self._row_to_job(row), False

    def mark_downloaded(
        self,
        job_id: int,
        *,
        source_path: Path,
        file_size: int,
        file_name: Optional[str] = None,
        file_ext: Optional[str] = None,
    ) -> PrintJob:
        now = utc_now_iso()
        with self._connect() as conn:
            if file_name is not None and file_ext is not None:
                conn.execute(
                    """
                    UPDATE print_jobs
                    SET status = ?, source_path = ?, file_size = ?,
                        file_name = ?, file_ext = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        JobStatus.DOWNLOADED.value,
                        str(source_path),
                        int(file_size),
                        file_name,
                        file_ext,
                        now,
                        job_id,
                    ),
                )
            else:
                conn.execute(
                    """
                    UPDATE print_jobs
                    SET status = ?, source_path = ?, file_size = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        JobStatus.DOWNLOADED.value,
                        str(source_path),
                        int(file_size),
                        now,
                        job_id,
                    ),
                )
            row = conn.execute(
                "SELECT * FROM print_jobs WHERE id = ?", (job_id,)
            ).fetchone()
            return self._row_to_job(row)

    def mark_converted(
        self,
        job_id: int,
        *,
        converted_path: Path,
        page_count: int,
        orientation: str,
        file_ext: Optional[str] = None,
    ) -> PrintJob:
        now = utc_now_iso()
        with self._connect() as conn:
            if file_ext is not None:
                conn.execute(
                    """
                    UPDATE print_jobs
                    SET status = ?, converted_path = ?, page_count = ?,
                        orientation = ?, file_ext = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        JobStatus.CONVERTED.value,
                        str(converted_path),
                        int(page_count),
                        orientation,
                        file_ext,
                        now,
                        job_id,
                    ),
                )
            else:
                conn.execute(
                    """
                    UPDATE print_jobs
                    SET status = ?, converted_path = ?, page_count = ?,
                        orientation = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        JobStatus.CONVERTED.value,
                        str(converted_path),
                        int(page_count),
                        orientation,
                        now,
                        job_id,
                    ),
                )
            row = conn.execute(
                "SELECT * FROM print_jobs WHERE id = ?", (job_id,)
            ).fetchone()
            return self._row_to_job(row)

    def mark_awaiting_selection(
        self,
        job_id: int,
        *,
        card_out_track_id: str,
        expires_in_seconds: int,
        now: Optional[datetime] = None,
    ) -> PrintJob:
        now_dt = _normalize_now(now)
        now_iso = now_dt.isoformat()
        expires_iso = (now_dt + timedelta(seconds=max(expires_in_seconds, 1))).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE print_jobs
                SET status = ?, card_out_track_id = ?, selection_expires_at = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    JobStatus.AWAITING_SELECTION.value,
                    card_out_track_id,
                    expires_iso,
                    now_iso,
                    job_id,
                ),
            )
            row = conn.execute(
                "SELECT * FROM print_jobs WHERE id = ?", (job_id,)
            ).fetchone()
            return self._row_to_job(row)

    def select_printer_for_confirm_if_awaiting(
        self,
        job_id: int,
        *,
        printer_id: str,
        printer_name: str,
        default_color: str = "bw",
        default_duplex: str = "simplex",
        now: Optional[datetime] = None,
    ) -> tuple[Optional[PrintJob], bool]:
        """Atomically transition AWAITING_SELECTION -> AWAITING_CONFIRM and reset options to printer defaults.

        Preserves selection_expires_at so both steps share the original 5-minute window.
        """
        now_iso = _normalize_now(now).isoformat()
        conn = self._connect(isolation_level=None)
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM print_jobs WHERE id = ?", (job_id,)
            ).fetchone()
            if row is None:
                conn.execute("ROLLBACK")
                return None, False

            job = self._row_to_job(row)
            if job.status != JobStatus.AWAITING_SELECTION:
                conn.execute("ROLLBACK")
                return job, False
            if job.selection_expires_at and job.selection_expires_at <= now_iso:
                conn.execute("ROLLBACK")
                return job, False

            norm_color = default_color if default_color in ("bw", "color") else "bw"
            norm_duplex = default_duplex if default_duplex in ("simplex", "duplex") else "simplex"
            conn.execute(
                """
                UPDATE print_jobs
                SET status = ?, printer_id = ?, printer_name = ?,
                    color_mode = ?, duplex = ?, effective_color = ?,
                    color_fallback = 0, updated_at = ?
                WHERE id = ? AND status = ?
                """,
                (
                    JobStatus.AWAITING_CONFIRM.value,
                    printer_id,
                    printer_name,
                    norm_color,
                    norm_duplex,
                    norm_color,
                    now_iso,
                    job_id,
                    JobStatus.AWAITING_SELECTION.value,
                ),
            )
            updated_row = conn.execute(
                "SELECT * FROM print_jobs WHERE id = ?", (job_id,)
            ).fetchone()
            conn.execute("COMMIT")
            return self._row_to_job(updated_row), True
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def back_to_selection_if_awaiting_confirm(
        self,
        job_id: int,
        *,
        now: Optional[datetime] = None,
    ) -> tuple[Optional[PrintJob], bool]:
        """Atomically transition AWAITING_CONFIRM -> AWAITING_SELECTION and clear selected printer.

        Preserves selection_expires_at.
        """
        now_iso = _normalize_now(now).isoformat()
        conn = self._connect(isolation_level=None)
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM print_jobs WHERE id = ?", (job_id,)
            ).fetchone()
            if row is None:
                conn.execute("ROLLBACK")
                return None, False

            job = self._row_to_job(row)
            if job.status != JobStatus.AWAITING_CONFIRM:
                conn.execute("ROLLBACK")
                return job, False
            if job.selection_expires_at and job.selection_expires_at <= now_iso:
                conn.execute("ROLLBACK")
                return job, False

            conn.execute(
                """
                UPDATE print_jobs
                SET status = ?, printer_id = '', printer_name = '', updated_at = ?
                WHERE id = ? AND status = ?
                """,
                (
                    JobStatus.AWAITING_SELECTION.value,
                    now_iso,
                    job_id,
                    JobStatus.AWAITING_CONFIRM.value,
                ),
            )
            updated_row = conn.execute(
                "SELECT * FROM print_jobs WHERE id = ?", (job_id,)
            ).fetchone()
            conn.execute("COMMIT")
            return self._row_to_job(updated_row), True
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def update_options_if_awaiting(
        self,
        job_id: int,
        *,
        color_mode: Optional[str] = None,
        duplex: Optional[str] = None,
        now: Optional[datetime] = None,
    ) -> tuple[Optional[PrintJob], bool]:
        """Update color_mode / duplex while job is AWAITING_CONFIRM without altering selection_expires_at."""
        now_iso = _normalize_now(now).isoformat()
        conn = self._connect(isolation_level=None)
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM print_jobs WHERE id = ?", (job_id,)
            ).fetchone()
            if row is None:
                conn.execute("ROLLBACK")
                return None, False

            job = self._row_to_job(row)
            if job.status != JobStatus.AWAITING_CONFIRM:
                conn.execute("ROLLBACK")
                return job, False
            if job.selection_expires_at and job.selection_expires_at <= now_iso:
                conn.execute("ROLLBACK")
                return job, False

            new_color = color_mode if color_mode in ("bw", "color") else job.color_mode
            new_duplex = duplex if duplex in ("simplex", "duplex") else job.duplex
            conn.execute(
                """
                UPDATE print_jobs
                SET color_mode = ?, duplex = ?, effective_color = ?, updated_at = ?
                WHERE id = ? AND status = ?
                """,
                (
                    new_color,
                    new_duplex,
                    new_color,
                    now_iso,
                    job_id,
                    JobStatus.AWAITING_CONFIRM.value,
                ),
            )
            updated_row = conn.execute(
                "SELECT * FROM print_jobs WHERE id = ?", (job_id,)
            ).fetchone()
            conn.execute("COMMIT")
            return self._row_to_job(updated_row), True
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def confirm_and_enqueue_if_awaiting_confirm(
        self,
        job_id: int,
        *,
        effective_color: Optional[str] = None,
        color_fallback: bool = False,
        duplex_phase: str = "none",
        now: Optional[datetime] = None,
    ) -> tuple[Optional[PrintJob], bool, int]:
        """Atomically transition AWAITING_CONFIRM -> QUEUED for the already-selected printer.

        Returns (job, transitioned, ahead_count).
        """
        now_dt = _normalize_now(now)
        now_iso = now_dt.isoformat()
        conn = self._connect(isolation_level=None)
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM print_jobs WHERE id = ?", (job_id,)
            ).fetchone()
            if row is None:
                conn.execute("ROLLBACK")
                return None, False, 0

            job = self._row_to_job(row)
            if job.status != JobStatus.AWAITING_CONFIRM:
                conn.execute("ROLLBACK")
                return job, False, 0
            if job.selection_expires_at and job.selection_expires_at <= now_iso:
                conn.execute("ROLLBACK")
                return job, False, 0

            ahead_row = conn.execute(
                """
                SELECT COUNT(*) AS cnt FROM print_jobs
                WHERE printer_id = ?
                  AND status IN (?, ?)
                  AND id != ?
                """,
                (
                    job.printer_id,
                    JobStatus.QUEUED.value,
                    JobStatus.PRINTING.value,
                    job_id,
                ),
            ).fetchone()
            ahead_count = int(ahead_row["cnt"]) if ahead_row else 0

            resolved_color = effective_color or job.effective_color or "bw"
            conn.execute(
                """
                UPDATE print_jobs
                SET status = ?, effective_color = ?, color_fallback = ?,
                    duplex_phase = ?, queued_at = ?, updated_at = ?
                WHERE id = ? AND status = ?
                """,
                (
                    JobStatus.QUEUED.value,
                    resolved_color,
                    1 if color_fallback else 0,
                    duplex_phase,
                    now_iso,
                    now_iso,
                    job_id,
                    JobStatus.AWAITING_CONFIRM.value,
                ),
            )
            updated_row = conn.execute(
                "SELECT * FROM print_jobs WHERE id = ?", (job_id,)
            ).fetchone()
            conn.execute("COMMIT")
            return self._row_to_job(updated_row), True, ahead_count
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def update_effective_print_settings(
        self,
        job_id: int,
        *,
        color_mode: Optional[str] = None,
        duplex: Optional[str] = None,
        effective_color: str = "bw",
        color_fallback: bool = False,
        duplex_phase: str = "none",
    ) -> PrintJob:
        now = utc_now_iso()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM print_jobs WHERE id = ?", (job_id,)
            ).fetchone()
            existing = self._row_to_job(row)
            conn.execute(
                """
                UPDATE print_jobs
                SET color_mode = ?, duplex = ?, effective_color = ?,
                    color_fallback = ?, duplex_phase = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    color_mode if color_mode is not None else existing.color_mode,
                    duplex if duplex is not None else existing.duplex,
                    effective_color,
                    1 if color_fallback else 0,
                    duplex_phase,
                    now,
                    job_id,
                ),
            )
            updated_row = conn.execute(
                "SELECT * FROM print_jobs WHERE id = ?", (job_id,)
            ).fetchone()
            return self._row_to_job(updated_row)

    def mark_queued(
        self,
        job_id: int,
        *,
        printer_id: Optional[str] = None,
        printer_name: Optional[str] = None,
        now: Optional[datetime] = None,
    ) -> PrintJob:
        now_iso = _normalize_now(now).isoformat()
        with self._connect() as conn:
            if printer_id is not None and printer_name is not None:
                conn.execute(
                    """
                    UPDATE print_jobs
                    SET status = ?, printer_id = ?, printer_name = ?,
                        queued_at = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        JobStatus.QUEUED.value,
                        printer_id,
                        printer_name,
                        now_iso,
                        now_iso,
                        job_id,
                    ),
                )
            else:
                conn.execute(
                    """
                    UPDATE print_jobs
                    SET status = ?, queued_at = COALESCE(queued_at, ?), updated_at = ?
                    WHERE id = ?
                    """,
                    (JobStatus.QUEUED.value, now_iso, now_iso, job_id),
                )
            row = conn.execute(
                "SELECT * FROM print_jobs WHERE id = ?", (job_id,)
            ).fetchone()
            return self._row_to_job(row)

    def select_and_enqueue_if_awaiting(
        self,
        job_id: int,
        *,
        printer_id: str,
        printer_name: str,
        effective_color: Optional[str] = None,
        color_fallback: bool = False,
        duplex_phase: str = "none",
        now: Optional[datetime] = None,
    ) -> tuple[Optional[PrintJob], bool, int]:
        """Atomically transition awaiting_selection -> queued for selected printer.

        Returns (job, transitioned, ahead_count).
        If job is already expired or no longer awaiting_selection, transitioned=False.
        """
        now_dt = _normalize_now(now)
        now_iso = now_dt.isoformat()
        conn = self._connect(isolation_level=None)
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM print_jobs WHERE id = ?", (job_id,)
            ).fetchone()
            if row is None:
                conn.execute("ROLLBACK")
                return None, False, 0

            job = self._row_to_job(row)
            if job.status != JobStatus.AWAITING_SELECTION:
                conn.execute("ROLLBACK")
                return job, False, 0

            if job.selection_expires_at and job.selection_expires_at <= now_iso:
                conn.execute("ROLLBACK")
                return job, False, 0

            ahead_row = conn.execute(
                """
                SELECT COUNT(*) AS cnt FROM print_jobs
                WHERE printer_id = ?
                  AND status IN (?, ?)
                  AND id != ?
                """,
                (
                    printer_id,
                    JobStatus.QUEUED.value,
                    JobStatus.PRINTING.value,
                    job_id,
                ),
            ).fetchone()
            ahead_count = int(ahead_row["cnt"]) if ahead_row else 0

            resolved_color = effective_color or job.effective_color or "bw"
            conn.execute(
                """
                UPDATE print_jobs
                SET status = ?, printer_id = ?, printer_name = ?,
                    effective_color = ?, color_fallback = ?, duplex_phase = ?,
                    queued_at = ?, updated_at = ?
                WHERE id = ? AND status = ?
                """,
                (
                    JobStatus.QUEUED.value,
                    printer_id,
                    printer_name,
                    resolved_color,
                    1 if color_fallback else 0,
                    duplex_phase,
                    now_iso,
                    now_iso,
                    job_id,
                    JobStatus.AWAITING_SELECTION.value,
                ),
            )
            updated_row = conn.execute(
                "SELECT * FROM print_jobs WHERE id = ?", (job_id,)
            ).fetchone()
            conn.execute("COMMIT")
            return self._row_to_job(updated_row), True, ahead_count
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def mark_awaiting_flip(
        self,
        job_id: int,
        *,
        remind_after_seconds: int = 600,
        expires_in_seconds: int = 1800,
        now: Optional[datetime] = None,
    ) -> PrintJob:
        """Transition PRINTING -> AWAITING_FLIP after odd pages are submitted (releasing FIFO worker)."""
        now_dt = _normalize_now(now)
        now_iso = now_dt.isoformat()
        remind_iso = (now_dt + timedelta(seconds=max(remind_after_seconds, 1))).isoformat()
        expires_iso = (now_dt + timedelta(seconds=max(expires_in_seconds, 1))).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE print_jobs
                SET status = ?, duplex_phase = ?, flip_remind_at = ?,
                    flip_expires_at = ?, flip_reminded = 0,
                    completed_at = NULL, cleanup_at = NULL, cleaned_up = 0,
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    JobStatus.AWAITING_FLIP.value,
                    "odd_done",
                    remind_iso,
                    expires_iso,
                    now_iso,
                    job_id,
                ),
            )
            row = conn.execute(
                "SELECT * FROM print_jobs WHERE id = ?", (job_id,)
            ).fetchone()
            return self._row_to_job(row)

    def continue_manual_duplex_if_awaiting_flip(
        self,
        job_id: int,
        *,
        now: Optional[datetime] = None,
    ) -> tuple[Optional[PrintJob], bool, int]:
        """Atomically transition awaiting_flip -> queued (phase 2 even pages)."""
        now_dt = _normalize_now(now)
        now_iso = now_dt.isoformat()
        conn = self._connect(isolation_level=None)
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM print_jobs WHERE id = ?", (job_id,)
            ).fetchone()
            if row is None:
                conn.execute("ROLLBACK")
                return None, False, 0

            job = self._row_to_job(row)
            if job.status != JobStatus.AWAITING_FLIP:
                conn.execute("ROLLBACK")
                return job, False, 0

            if job.flip_expires_at and job.flip_expires_at <= now_iso:
                conn.execute("ROLLBACK")
                return job, False, 0

            ahead_row = conn.execute(
                """
                SELECT COUNT(*) AS cnt FROM print_jobs
                WHERE printer_id = ?
                  AND status IN (?, ?)
                  AND id != ?
                """,
                (
                    job.printer_id,
                    JobStatus.QUEUED.value,
                    JobStatus.PRINTING.value,
                    job_id,
                ),
            ).fetchone()
            ahead_count = int(ahead_row["cnt"]) if ahead_row else 0

            conn.execute(
                """
                UPDATE print_jobs
                SET status = ?, duplex_phase = ?, queued_at = ?, updated_at = ?
                WHERE id = ? AND status = ?
                """,
                (
                    JobStatus.QUEUED.value,
                    "even_queued",
                    now_iso,
                    now_iso,
                    job_id,
                    JobStatus.AWAITING_FLIP.value,
                ),
            )
            updated_row = conn.execute(
                "SELECT * FROM print_jobs WHERE id = ?", (job_id,)
            ).fetchone()
            conn.execute("COMMIT")
            return self._row_to_job(updated_row), True, ahead_count
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def cancel_if_awaiting(
        self,
        job_id: int,
        *,
        delete_after_seconds: int = 0,
        now: Optional[datetime] = None,
    ) -> tuple[Optional[PrintJob], bool]:
        """Atomically transition awaiting_selection / awaiting_confirm / awaiting_flip -> cancelled."""
        now_dt = _normalize_now(now)
        now_iso = now_dt.isoformat()
        cleanup_iso = (now_dt + timedelta(seconds=max(delete_after_seconds, 0))).isoformat()
        conn = self._connect(isolation_level=None)
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM print_jobs WHERE id = ?", (job_id,)
            ).fetchone()
            if row is None:
                conn.execute("ROLLBACK")
                return None, False

            job = self._row_to_job(row)
            if job.status not in (
                JobStatus.AWAITING_SELECTION,
                JobStatus.AWAITING_CONFIRM,
                JobStatus.AWAITING_FLIP,
            ):
                conn.execute("ROLLBACK")
                return job, False

            conn.execute(
                """
                UPDATE print_jobs
                SET status = ?, updated_at = ?, completed_at = ?,
                    cleanup_at = ?, cleaned_up = 0
                WHERE id = ? AND status IN (?, ?, ?)
                """,
                (
                    JobStatus.CANCELLED.value,
                    now_iso,
                    now_iso,
                    cleanup_iso,
                    job_id,
                    JobStatus.AWAITING_SELECTION.value,
                    JobStatus.AWAITING_CONFIRM.value,
                    JobStatus.AWAITING_FLIP.value,
                ),
            )
            updated_row = conn.execute(
                "SELECT * FROM print_jobs WHERE id = ?", (job_id,)
            ).fetchone()
            conn.execute("COMMIT")
            return self._row_to_job(updated_row), True
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def expire_if_awaiting(
        self,
        job_id: int,
        *,
        delete_after_seconds: int = 0,
        now: Optional[datetime] = None,
    ) -> tuple[Optional[PrintJob], bool]:
        """Atomically transition awaiting_selection or awaiting_confirm -> expired."""
        now_dt = _normalize_now(now)
        now_iso = now_dt.isoformat()
        cleanup_iso = (now_dt + timedelta(seconds=max(delete_after_seconds, 0))).isoformat()
        conn = self._connect(isolation_level=None)
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM print_jobs WHERE id = ?", (job_id,)
            ).fetchone()
            if row is None:
                conn.execute("ROLLBACK")
                return None, False

            job = self._row_to_job(row)
            if job.status not in (
                JobStatus.AWAITING_SELECTION,
                JobStatus.AWAITING_CONFIRM,
            ):
                conn.execute("ROLLBACK")
                return job, False

            conn.execute(
                """
                UPDATE print_jobs
                SET status = ?, error_message = ?, updated_at = ?,
                    completed_at = ?, cleanup_at = ?, cleaned_up = 0
                WHERE id = ? AND status IN (?, ?)
                """,
                (
                    JobStatus.EXPIRED.value,
                    "选机超时，已自动取消",
                    now_iso,
                    now_iso,
                    cleanup_iso,
                    job_id,
                    JobStatus.AWAITING_SELECTION.value,
                    JobStatus.AWAITING_CONFIRM.value,
                ),
            )
            updated_row = conn.execute(
                "SELECT * FROM print_jobs WHERE id = ?", (job_id,)
            ).fetchone()
            conn.execute("COMMIT")
            return self._row_to_job(updated_row), True
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def expire_if_awaiting_flip(
        self,
        job_id: int,
        *,
        delete_after_seconds: int = 0,
        now: Optional[datetime] = None,
    ) -> tuple[Optional[PrintJob], bool]:
        """Atomically transition awaiting_flip -> expired."""
        now_dt = _normalize_now(now)
        now_iso = now_dt.isoformat()
        cleanup_iso = (now_dt + timedelta(seconds=max(delete_after_seconds, 0))).isoformat()
        conn = self._connect(isolation_level=None)
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM print_jobs WHERE id = ?", (job_id,)
            ).fetchone()
            if row is None:
                conn.execute("ROLLBACK")
                return None, False

            job = self._row_to_job(row)
            if job.status != JobStatus.AWAITING_FLIP:
                conn.execute("ROLLBACK")
                return job, False

            conn.execute(
                """
                UPDATE print_jobs
                SET status = ?, error_message = ?, updated_at = ?,
                    completed_at = ?, cleanup_at = ?, cleaned_up = 0
                WHERE id = ? AND status = ?
                """,
                (
                    JobStatus.EXPIRED.value,
                    "手动双面超时，偶数页未打印",
                    now_iso,
                    now_iso,
                    cleanup_iso,
                    job_id,
                    JobStatus.AWAITING_FLIP.value,
                ),
            )
            updated_row = conn.execute(
                "SELECT * FROM print_jobs WHERE id = ?", (job_id,)
            ).fetchone()
            conn.execute("COMMIT")
            return self._row_to_job(updated_row), True
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def mark_flip_reminded(self, job_id: int, *, now: Optional[datetime] = None) -> bool:
        """Atomically mark flip_reminded=1 if not already reminded; returns True iff updated."""
        now_iso = _normalize_now(now).isoformat()
        with self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE print_jobs
                SET flip_reminded = 1, updated_at = ?
                WHERE id = ? AND status = ? AND flip_reminded = 0
                """,
                (now_iso, job_id, JobStatus.AWAITING_FLIP.value),
            )
            return cur.rowcount > 0

    def mark_printing(self, job_id: int) -> PrintJob:
        now = utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                "UPDATE print_jobs SET status = ?, updated_at = ? WHERE id = ?",
                (JobStatus.PRINTING.value, now, job_id),
            )
            row = conn.execute(
                "SELECT * FROM print_jobs WHERE id = ?", (job_id,)
            ).fetchone()
            return self._row_to_job(row)

    def claim_next_queued_job(self, printer_id: str) -> Optional[PrintJob]:
        """Atomically claim the earliest FIFO queued job for a specific printer.

        Transitions queued -> printing inside a BEGIN IMMEDIATE transaction.
        """
        now_iso = utc_now_iso()
        conn = self._connect(isolation_level=None)
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                """
                SELECT * FROM print_jobs
                WHERE printer_id = ? AND status = ?
                ORDER BY COALESCE(queued_at, updated_at, created_at) ASC, id ASC
                LIMIT 1
                """,
                (printer_id, JobStatus.QUEUED.value),
            ).fetchone()
            if row is None:
                conn.execute("ROLLBACK")
                return None

            job_id = int(row["id"])
            conn.execute(
                """
                UPDATE print_jobs
                SET status = ?, updated_at = ?
                WHERE id = ? AND status = ?
                """,
                (JobStatus.PRINTING.value, now_iso, job_id, JobStatus.QUEUED.value),
            )
            updated_row = conn.execute(
                "SELECT * FROM print_jobs WHERE id = ?", (job_id,)
            ).fetchone()
            conn.execute("COMMIT")
            return self._row_to_job(updated_row)
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def count_ahead_jobs(
        self,
        printer_id: str,
        *,
        exclude_job_id: Optional[int] = None,
    ) -> int:
        """Count queued + printing jobs on a printer (optionally excluding one job)."""
        with self._connect() as conn:
            if exclude_job_id is not None:
                row = conn.execute(
                    """
                    SELECT COUNT(*) AS cnt FROM print_jobs
                    WHERE printer_id = ? AND status IN (?, ?) AND id != ?
                    """,
                    (
                        printer_id,
                        JobStatus.QUEUED.value,
                        JobStatus.PRINTING.value,
                        exclude_job_id,
                    ),
                ).fetchone()
            else:
                row = conn.execute(
                    """
                    SELECT COUNT(*) AS cnt FROM print_jobs
                    WHERE printer_id = ? AND status IN (?, ?)
                    """,
                    (
                        printer_id,
                        JobStatus.QUEUED.value,
                        JobStatus.PRINTING.value,
                    ),
                ).fetchone()
            return int(row["cnt"]) if row else 0

    def mark_done(
        self,
        job_id: int,
        *,
        backend_record_path: Optional[str] = None,
        delete_after_seconds: int = 600,
        duplex_phase: Optional[str] = None,
    ) -> PrintJob:
        now_dt = datetime.now(timezone.utc)
        now_iso = now_dt.isoformat()
        cleanup_iso = (now_dt + timedelta(seconds=delete_after_seconds)).isoformat()
        with self._connect() as conn:
            if duplex_phase is not None:
                conn.execute(
                    """
                    UPDATE print_jobs
                    SET status = ?, backend_record_path = ?, error_message = NULL,
                        duplex_phase = ?, updated_at = ?, completed_at = ?,
                        cleanup_at = ?, cleaned_up = 0
                    WHERE id = ?
                    """,
                    (
                        JobStatus.DONE.value,
                        backend_record_path,
                        duplex_phase,
                        now_iso,
                        now_iso,
                        cleanup_iso,
                        job_id,
                    ),
                )
            else:
                conn.execute(
                    """
                    UPDATE print_jobs
                    SET status = ?, backend_record_path = ?, error_message = NULL,
                        updated_at = ?, completed_at = ?, cleanup_at = ?, cleaned_up = 0
                    WHERE id = ?
                    """,
                    (
                        JobStatus.DONE.value,
                        backend_record_path,
                        now_iso,
                        now_iso,
                        cleanup_iso,
                        job_id,
                    ),
                )
            row = conn.execute(
                "SELECT * FROM print_jobs WHERE id = ?", (job_id,)
            ).fetchone()
            return self._row_to_job(row)

    def mark_failed(
        self,
        job_id: int,
        *,
        error_message: str,
        delete_after_seconds: int = 86400,
    ) -> PrintJob:
        now_dt = datetime.now(timezone.utc)
        now_iso = now_dt.isoformat()
        cleanup_iso = (now_dt + timedelta(seconds=delete_after_seconds)).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE print_jobs
                SET status = ?, error_message = ?,
                    updated_at = ?, completed_at = ?, cleanup_at = ?, cleaned_up = 0
                WHERE id = ?
                """,
                (
                    JobStatus.FAILED.value,
                    error_message,
                    now_iso,
                    now_iso,
                    cleanup_iso,
                    job_id,
                ),
            )
            row = conn.execute(
                "SELECT * FROM print_jobs WHERE id = ?", (job_id,)
            ).fetchone()
            return self._row_to_job(row)

    def get_by_id(self, job_id: int) -> Optional[PrintJob]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM print_jobs WHERE id = ?", (job_id,)
            ).fetchone()
            return self._row_to_job(row) if row else None

    def get_by_msg_id(self, msg_id: str) -> Optional[PrintJob]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM print_jobs WHERE msg_id = ?", (msg_id,)
            ).fetchone()
            return self._row_to_job(row) if row else None

    def get_by_card_out_track_id(self, out_track_id: str) -> Optional[PrintJob]:
        if not out_track_id:
            return None
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM print_jobs WHERE card_out_track_id = ?",
                (out_track_id,),
            ).fetchone()
            return self._row_to_job(row) if row else None

    def list_jobs(self, limit: int = 50) -> list[PrintJob]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM print_jobs ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
            return [self._row_to_job(row) for row in rows]

    def list_expired_selections(self, now: Optional[datetime] = None) -> list[PrintJob]:
        now_iso = _normalize_now(now).isoformat()
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM print_jobs
                WHERE status IN (?, ?)
                  AND selection_expires_at IS NOT NULL
                  AND selection_expires_at <= ?
                ORDER BY id ASC
                """,
                (
                    JobStatus.AWAITING_SELECTION.value,
                    JobStatus.AWAITING_CONFIRM.value,
                    now_iso,
                ),
            ).fetchall()
            return [self._row_to_job(row) for row in rows]

    def list_flip_jobs_needing_reminder(self, now: Optional[datetime] = None) -> list[PrintJob]:
        now_iso = _normalize_now(now).isoformat()
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM print_jobs
                WHERE status = ?
                  AND flip_reminded = 0
                  AND flip_remind_at IS NOT NULL
                  AND flip_remind_at <= ?
                  AND (flip_expires_at IS NULL OR flip_expires_at > ?)
                ORDER BY id ASC
                """,
                (JobStatus.AWAITING_FLIP.value, now_iso, now_iso),
            ).fetchall()
            return [self._row_to_job(row) for row in rows]

    def list_expired_flips(self, now: Optional[datetime] = None) -> list[PrintJob]:
        now_iso = _normalize_now(now).isoformat()
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM print_jobs
                WHERE status = ?
                  AND flip_expires_at IS NOT NULL
                  AND flip_expires_at <= ?
                ORDER BY id ASC
                """,
                (JobStatus.AWAITING_FLIP.value, now_iso),
            ).fetchall()
            return [self._row_to_job(row) for row in rows]

    def list_unfinished_jobs(self) -> list[PrintJob]:
        """Return all jobs not yet in terminal state (done/failed/cancelled/expired), oldest first."""
        unfinished = (
            JobStatus.RECEIVED.value,
            JobStatus.DOWNLOADED.value,
            JobStatus.CONVERTED.value,
            JobStatus.AWAITING_SELECTION.value,
            JobStatus.AWAITING_CONFIRM.value,
            JobStatus.QUEUED.value,
            JobStatus.PRINTING.value,
            JobStatus.AWAITING_FLIP.value,
        )
        placeholders = ",".join("?" for _ in unfinished)
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM print_jobs WHERE status IN ({placeholders}) ORDER BY id ASC",
                unfinished,
            ).fetchall()
            return [self._row_to_job(row) for row in rows]

    def cleanup_expired_files(self, now: Optional[datetime] = None) -> int:
        """Delete local source/converted files for jobs past cleanup_at.

        Returns the number of jobs whose files were cleaned up.
        """
        current = _normalize_now(now)
        now_iso = current.isoformat()

        cleaned_jobs = 0
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM print_jobs
                WHERE cleaned_up = 0
                  AND cleanup_at IS NOT NULL
                  AND cleanup_at <= ?
                """,
                (now_iso,),
            ).fetchall()

            for row in rows:
                job = self._row_to_job(row)
                self._remove_job_files(job)
                conn.execute(
                    "UPDATE print_jobs SET cleaned_up = 1, updated_at = ? WHERE id = ?",
                    (now_iso, job.id),
                )
                cleaned_jobs += 1

        return cleaned_jobs

    def _remove_job_files(self, job: PrintJob) -> None:
        work_root = self.work_dir.resolve()
        for raw_path in (job.source_path, job.converted_path):
            if not raw_path:
                continue
            path = Path(raw_path)
            try:
                resolved = path.resolve()
            except OSError:
                continue
            # Safety guard: only delete files inside work_dir
            if work_root not in resolved.parents:
                continue
            if resolved.is_file():
                try:
                    resolved.unlink()
                except OSError:
                    pass
            parent = resolved.parent
            if parent != work_root and parent.exists():
                try:
                    if not any(parent.iterdir()):
                        shutil.rmtree(parent, ignore_errors=True)
                except OSError:
                    pass

"""Comprehensive v2 unit and integration tests (multi-user, FIFO queue, multi-printer, interactive cards).

All tests are 100% mocked: zero real DingTalk, printer, or WPS network calls.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

from app import simulate
from app.cards import (
    DingTalkCardMessenger,
    MockCardMessenger,
    parse_card_callback_payload,
)
from app.config import (
    AppConfig,
    CardConfig,
    CupsConfig,
    DingTalkCredentials,
    LimitsConfig,
    RetentionConfig,
    SumatraConfig,
    load_config,
)
from app.downloader import LocalFileDownloader
from app.models import (
    CardCallbackEvent,
    IncomingFileMessage,
    JobStatus,
    PrinterConfig,
    PrintOptions,
    PrintResult,
    utc_now_iso,
)
from app.print_backends import MockPrinterBackend, PrinterBackend
from app.queue import JobQueue
from app.service import PrintBotService
from tests.conftest import create_pdf


def _make_v2_config(
    tmp_path: Path,
    *,
    template_id: str = "tpl_select_printer_v2",
    card_enabled: bool = True,
    selection_timeout_sec: int = 300,
) -> AppConfig:
    cfg = AppConfig(
        backend="mock",
        work_dir=tmp_path / "work",
        printers={
            "1": PrinterConfig(
                printer_id="1",
                system_name="Printer_Office",
                display_name="办公室打印机",
            ),
            "2": PrinterConfig(
                printer_id="2",
                system_name="Printer_SiteA",
                display_name="中登打印机",
            ),
        },
        default_printer="1",
        print_defaults=PrintOptions(),
        limits=LimitsConfig(),
        retention=RetentionConfig(),
        allowed_staff_ids=frozenset({"staff_alice", "staff_bob"}),
        sumatra=SumatraConfig(),
        cups=CupsConfig(),
        card=CardConfig(enabled=card_enabled, template_id=template_id),
        selection_timeout_sec=selection_timeout_sec,
        credentials=DingTalkCredentials("cid", "csec", "rcode"),
    )
    cfg.ensure_directories()
    return cfg


def _make_msg(local_path: Path, *, msg_id: str, sender: str) -> IncomingFileMessage:
    return IncomingFileMessage(
        msg_id=msg_id,
        sender_staff_id=sender,
        sender_nick=sender,
        conversation_type="1",
        msg_type="file",
        file_name=local_path.name,
        download_code=f"local://{local_path}",
        raw_local_path=local_path,
    )


def test_config_parses_both_new_and_legacy_printer_formats_and_card_env(
    tmp_path: Path,
) -> None:
    # 1. New dict format + card env override + multi-user staff ids
    new_cfg_file = tmp_path / "new_config.yaml"
    new_cfg_file.write_text(
        """
backend: mock
printers:
  "1":
    display_name: "办公室打印机"
    system_name: "Printer_Office"
  "2":
    display_name: "中登打印机"
    system_name: "Printer_SiteA"
default_printer: "1"
selection_timeout_sec: 180
card:
  enabled: true
  template_id: "yaml_fallback_tpl"
""",
        encoding="utf-8",
    )
    cfg_new = load_config(
        config_path=new_cfg_file,
        env={
            "ALLOWED_STAFF_IDS": "user_1, user_2，user_3",
            "DINGTALK_CARD_TEMPLATE_ID": "env_priority_tpl",
        },
    )
    assert cfg_new.printers["1"].display_name == "办公室打印机"
    assert cfg_new.printers["1"].system_name == "Printer_Office"
    assert cfg_new.printers["2"].display_name == "中登打印机"
    assert cfg_new.printers["2"].system_name == "Printer_SiteA"
    assert cfg_new.allowed_staff_ids == frozenset({"user_1", "user_2", "user_3"})
    assert cfg_new.card.enabled is True
    assert cfg_new.card.template_id == "env_priority_tpl"
    assert cfg_new.selection_timeout_sec == 180

    # 2. Legacy string format remains fully compatible
    old_cfg_file = tmp_path / "old_config.yaml"
    old_cfg_file.write_text(
        """
backend: mock
printers:
  "1": "Printer_Office"
default_printer: "1"
""",
        encoding="utf-8",
    )
    cfg_old = load_config(config_path=old_cfg_file, env={})
    assert cfg_old.printers["1"].system_name == "Printer_Office"
    assert cfg_old.printers["1"].display_name == "1 号机"
    assert cfg_old.card.enabled is True
    assert cfg_old.card.template_id == ""
    assert cfg_old.selection_timeout_sec == 300


def test_sqlite_smooth_migration_preserves_v1_history(tmp_path: Path) -> None:
    """Old v1 SQLite database without v2 columns upgrades cleanly without losing rows."""
    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE print_jobs (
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
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            completed_at TEXT,
            cleanup_at TEXT,
            cleaned_up INTEGER NOT NULL DEFAULT 0
        );
        INSERT INTO print_jobs (
            msg_id, sender_staff_id, file_name, file_ext, file_size, page_count,
            orientation, printer_id, printer_name, status, created_at, updated_at
        ) VALUES (
            'v1_hist_001', 'staff_alice', '历史文件.pdf', '.pdf', 1024, 2,
            'portrait', '1', 'Printer_Office', 'done',
            '2026-12-01T00:00:00+00:00', '2026-12-01T00:00:00+00:00'
        );
        """
    )
    conn.commit()
    conn.close()

    # Open with v2 JobQueue -> smooth migration
    queue = JobQueue(db_path, work_dir=tmp_path)
    hist = queue.get_by_msg_id("v1_hist_001")
    assert hist is not None
    assert hist.status == JobStatus.DONE
    assert hist.file_name == "历史文件.pdf"
    assert hist.card_out_track_id is None

    # New v2 operations work on migrated DB
    new_job, created = queue.create_if_absent(
        msg_id="v2_new_001",
        sender_staff_id="staff_bob",
        file_name="新文件.pdf",
        file_ext=".pdf",
        printer_id="1",
        printer_name="Printer_Office",
    )
    assert created is True
    assert new_job.id is not None
    awaiting = queue.mark_awaiting_selection(
        new_job.id, card_out_track_id="track_v2_1", expires_in_seconds=300
    )
    assert awaiting.status == JobStatus.AWAITING_SELECTION
    assert queue.get_by_card_out_track_id("track_v2_1") is not None


def test_multi_user_isolation_and_cross_user_card_click_rejected(
    tmp_path: Path,
) -> None:
    """Two users concurrently submit & select different printers; clicking another user's card is rejected."""
    cfg = _make_v2_config(tmp_path)
    pdf_a = create_pdf(tmp_path / "alice_doc.pdf", pages=2)
    pdf_b = create_pdf(tmp_path / "bob_doc.pdf", pages=3)

    card_messenger = MockCardMessenger()
    backend = MockPrinterBackend(cfg.mock_prints_dir)
    service = PrintBotService(
        cfg,
        downloader=LocalFileDownloader(),
        backend=backend,
        card_messenger=card_messenger,
    )
    service.start_workers()
    try:
        alice_replies: list[str] = []
        bob_replies: list[str] = []

        with ThreadPoolExecutor(max_workers=2) as pool:
            f_a = pool.submit(
                service.handle_file_message,
                _make_msg(pdf_a, msg_id="msg_alice_1", sender="staff_alice"),
                reply_cb=alice_replies.append,
            )
            f_b = pool.submit(
                service.handle_file_message,
                _make_msg(pdf_b, msg_id="msg_bob_1", sender="staff_bob"),
                reply_cb=bob_replies.append,
            )
            out_a = f_a.result()
            out_b = f_b.result()

        assert out_a.job is not None and out_b.job is not None
        assert out_a.job.status == JobStatus.AWAITING_SELECTION
        assert out_b.job.status == JobStatus.AWAITING_SELECTION
        assert out_a.job.source_path != out_b.job.source_path
        assert Path(out_a.job.source_path).parent != Path(out_b.job.source_path).parent
        assert out_a.card_out_track_id != out_b.card_out_track_id

        # Bob attempts to click Alice's card -> MUST be rejected & audited
        bad_click = service.handle_card_callback(
            CardCallbackEvent(
                clicker_staff_id="staff_bob",
                out_track_id=out_a.card_out_track_id or "",
                action="print_to:2",
            )
        )
        assert bad_click.handled is False
        assert bad_click.reason == "unauthorized"
        assert service.queue.get_by_id(out_a.job.id).status == JobStatus.AWAITING_SELECTION

        # Audit log records unauthorized click attempt
        audit_entries = [
            json.loads(line)
            for line in (cfg.logs_dir / "audit.jsonl").read_text(encoding="utf-8").splitlines()
        ]
        assert any(e["result"] == "card_callback_unauthorized" for e in audit_entries)

        # Alice chooses Printer 1 (办公室打印机) & confirms, Bob chooses Printer 2 (中登打印机) & confirms
        cb_a = service.handle_card_callback(
            CardCallbackEvent(
                clicker_staff_id="staff_alice",
                out_track_id=out_a.card_out_track_id or "",
                action="print_to:1",
            )
        )
        cb_a_confirm = service.handle_card_callback(
            CardCallbackEvent(
                clicker_staff_id="staff_alice",
                out_track_id=out_a.card_out_track_id or "",
                action="confirm_print",
            )
        )
        cb_b = service.handle_card_callback(
            CardCallbackEvent(
                clicker_staff_id="staff_bob",
                out_track_id=out_b.card_out_track_id or "",
                action="print_to:2",
            )
        )
        cb_b_confirm = service.handle_card_callback(
            CardCallbackEvent(
                clicker_staff_id="staff_bob",
                out_track_id=out_b.card_out_track_id or "",
                action="confirm_print",
            )
        )
        assert cb_a.handled is True and cb_a_confirm.handled is True
        assert cb_b.handled is True and cb_b_confirm.handled is True
        assert service.wait_for_idle(timeout=5.0)

        final_a = service.queue.get_by_id(out_a.job.id)
        final_b = service.queue.get_by_id(out_b.job.id)
        assert final_a.status == JobStatus.DONE
        assert final_a.printer_id == "1"
        assert final_a.printer_name == "Printer_Office"
        assert final_b.status == JobStatus.DONE
        assert final_b.printer_id == "2"
        assert final_b.printer_name == "Printer_SiteA"

        # Card terminal texts use display_name and never say "打印成功"
        card_a_text = card_messenger.cards_by_id[out_a.card_out_track_id]["card_params"]["status_text"]
        card_b_text = card_messenger.cards_by_id[out_b.card_out_track_id]["card_params"]["status_text"]
        assert "办公室打印机" in card_a_text
        assert "中登打印机" in card_b_text
        assert "打印成功" not in card_a_text
        assert "打印成功" not in card_b_text
        assert all("打印成功" not in r for r in alice_replies + bob_replies)
    finally:
        service.stop_workers()


class _ControlledBackend(PrinterBackend):
    """Test backend with per-printer gating to prove FIFO ordering and cross-printer parallelism."""

    name = "controlled"

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.started_order: dict[str, list[str]] = {"1": [], "2": []}
        self.finished_order: dict[str, list[str]] = {"1": [], "2": []}
        self.active_per_printer: dict[str, int] = {"1": 0, "2": 0}
        self.max_concurrency: dict[str, int] = {"1": 0, "2": 0}
        self.p1_first_started = threading.Event()
        self.p1_release = threading.Event()
        self.p2_finished = threading.Event()

    def print_pdf(
        self,
        path: Path,
        printer: PrinterConfig,
        options: PrintOptions,
    ) -> PrintResult:
        pid = printer.printer_id
        with self._lock:
            self.active_per_printer[pid] += 1
            self.max_concurrency[pid] = max(
                self.max_concurrency[pid], self.active_per_printer[pid]
            )
            self.started_order[pid].append(path.name)
            is_first_p1 = pid == "1" and len(self.started_order["1"]) == 1

        if is_first_p1:
            self.p1_first_started.set()
            assert self.p1_release.wait(timeout=5.0), "Timed out waiting to release Printer 1"
        else:
            time.sleep(0.03)

        with self._lock:
            self.finished_order[pid].append(path.name)
            self.active_per_printer[pid] -= 1
            if pid == "2":
                self.p2_finished.set()

        return PrintResult(
            backend=self.name,
            printer_id=pid,
            printer_name=printer.system_name,
            pdf_path=str(path),
            submitted_at=utc_now_iso(),
        )


def test_same_printer_strict_fifo_and_two_printers_run_in_parallel(
    tmp_path: Path,
) -> None:
    """Printer 1 prints A -> B -> C strictly serially (FIFO) while Printer 2 finishes in parallel."""
    cfg = _make_v2_config(tmp_path)
    pdf_1 = create_pdf(tmp_path / "p1_first.pdf", pages=1)
    pdf_2 = create_pdf(tmp_path / "p1_second.pdf", pages=1)
    pdf_3 = create_pdf(tmp_path / "p1_third.pdf", pages=1)
    pdf_p2 = create_pdf(tmp_path / "p2_fast.pdf", pages=1)

    backend = _ControlledBackend()
    cards = MockCardMessenger()
    service = PrintBotService(
        cfg,
        downloader=LocalFileDownloader(),
        backend=backend,
        card_messenger=cards,
    )
    service.start_workers()
    try:
        o1 = service.handle_file_message(_make_msg(pdf_1, msg_id="fifo_1", sender="staff_alice"))
        o2 = service.handle_file_message(_make_msg(pdf_2, msg_id="fifo_2", sender="staff_alice"))
        o3 = service.handle_file_message(_make_msg(pdf_3, msg_id="fifo_3", sender="staff_bob"))
        op2 = service.handle_file_message(_make_msg(pdf_p2, msg_id="par_p2", sender="staff_bob"))

        # Select & confirm Printer 1 for job 1 -> starts printing & holds on barrier
        service.handle_card_callback(
            CardCallbackEvent("staff_alice", o1.card_out_track_id or "", "print_to:1")
        )
        cb1 = service.handle_card_callback(
            CardCallbackEvent("staff_alice", o1.card_out_track_id or "", "confirm_print")
        )
        assert cb1.ahead_count == 0
        assert backend.p1_first_started.wait(timeout=3.0)

        # While Printer 1 is busy printing job 1, enqueue job 2 and job 3 on Printer 1
        service.handle_card_callback(
            CardCallbackEvent("staff_alice", o2.card_out_track_id or "", "print_to:1")
        )
        cb2 = service.handle_card_callback(
            CardCallbackEvent("staff_alice", o2.card_out_track_id or "", "confirm_print")
        )
        service.handle_card_callback(
            CardCallbackEvent("staff_bob", o3.card_out_track_id or "", "print_to:1")
        )
        cb3 = service.handle_card_callback(
            CardCallbackEvent("staff_bob", o3.card_out_track_id or "", "confirm_print")
        )
        assert cb2.ahead_count == 1
        assert cb3.ahead_count == 2

        # Enqueue job on Printer 2 while Printer 1 is STILL blocked!
        service.handle_card_callback(
            CardCallbackEvent("staff_bob", op2.card_out_track_id or "", "print_to:2")
        )
        cbp2 = service.handle_card_callback(
            CardCallbackEvent("staff_bob", op2.card_out_track_id or "", "confirm_print")
        )
        assert cbp2.ahead_count == 0
        # Printer 2 MUST finish BEFORE Printer 1 is released -> proves true parallelism
        assert backend.p2_finished.wait(timeout=3.0)
        assert len(backend.finished_order["1"]) == 0
        assert backend.finished_order["2"] == ["p2_fast.pdf"]

        # Release Printer 1 and wait for all jobs to drain
        backend.p1_release.set()
        assert service.wait_for_idle(timeout=5.0)

        # Strict FIFO and strict single concurrency on Printer 1
        assert backend.max_concurrency["1"] == 1
        assert backend.started_order["1"] == [
            "p1_first.pdf",
            "p1_second.pdf",
            "p1_third.pdf",
        ]
        assert backend.finished_order["1"] == [
            "p1_first.pdf",
            "p1_second.pdf",
            "p1_third.pdf",
        ]
    finally:
        backend.p1_release.set()
        service.stop_workers()


def test_card_cancel_duplicate_click_and_expired_click(tmp_path: Path) -> None:
    """Tests cancel + file cleanup, duplicate click idempotency, and expired click rejection."""
    cfg = _make_v2_config(tmp_path, selection_timeout_sec=60)
    cards = MockCardMessenger()
    backend = MockPrinterBackend(cfg.mock_prints_dir)
    service = PrintBotService(
        cfg,
        downloader=LocalFileDownloader(),
        backend=backend,
        card_messenger=cards,
    )

    # 1. Cancel cleans up files and updates card to 已取消打印
    pdf1 = create_pdf(tmp_path / "cancel_me.pdf", pages=1)
    o1 = service.handle_file_message(_make_msg(pdf1, msg_id="cb_cancel", sender="staff_alice"))
    assert o1.job is not None
    src1 = Path(o1.job.source_path)
    assert src1.is_file()

    res_cancel = service.handle_card_callback(
        CardCallbackEvent("staff_alice", o1.card_out_track_id or "", "cancel")
    )
    assert res_cancel.handled is True
    assert res_cancel.job.status == JobStatus.CANCELLED
    assert not src1.exists()
    assert cards.cards_by_id[o1.card_out_track_id]["card_params"]["status_text"] == "已取消打印"
    assert cards.cards_by_id[o1.card_out_track_id]["card_params"]["show_buttons"] == "false"

    # Clicking print after cancel is idempotently ignored
    res_dup_after_cancel = service.handle_card_callback(
        CardCallbackEvent("staff_alice", o1.card_out_track_id or "", "print_to:1")
    )
    assert res_dup_after_cancel.handled is False
    assert res_dup_after_cancel.duplicate_or_terminal is True
    assert len(backend.calls) == 0

    # 2. Duplicate click on already-enqueued job does not re-enqueue
    pdf2 = create_pdf(tmp_path / "dup_click.pdf", pages=1)
    o2 = service.handle_file_message(_make_msg(pdf2, msg_id="cb_dup", sender="staff_alice"))
    service.handle_card_callback(
        CardCallbackEvent("staff_alice", o2.card_out_track_id or "", "print_to:1")
    )
    first_click = service.handle_card_callback(
        CardCallbackEvent("staff_alice", o2.card_out_track_id or "", "confirm_print")
    )
    second_click = service.handle_card_callback(
        CardCallbackEvent("staff_alice", o2.card_out_track_id or "", "print_to:2")
    )
    assert first_click.handled is True
    assert first_click.job.status == JobStatus.QUEUED
    assert second_click.handled is False
    assert second_click.duplicate_or_terminal is True
    assert service.queue.get_by_id(o2.job.id).printer_id == "1"

    # 3. Clicking an expired card marks expired + cleans up, does NOT enqueue
    pdf3 = create_pdf(tmp_path / "late_click.pdf", pages=1)
    o3 = service.handle_file_message(_make_msg(pdf3, msg_id="cb_exp", sender="staff_alice"))
    src3 = Path(o3.job.source_path)
    late_now = datetime.now(timezone.utc) + timedelta(seconds=120)
    late_click = service.handle_card_callback(
        CardCallbackEvent("staff_alice", o3.card_out_track_id or "", "print_to:1"),
        now=late_now,
    )
    assert late_click.handled is False
    assert late_click.reason == "expired"
    assert service.queue.get_by_id(o3.job.id).status == JobStatus.EXPIRED
    assert not src3.exists()
    assert cards.cards_by_id[o3.card_out_track_id]["card_params"]["status_text"] == "已超时取消"


def test_selection_timeout_expires_and_falls_back_to_text_when_card_update_fails(
    tmp_path: Path,
) -> None:
    """Timeout scanner marks awaiting_selection -> expired, deletes files, updates card (or sends text fallback)."""
    cfg = _make_v2_config(tmp_path, selection_timeout_sec=30)
    cards = MockCardMessenger(fail_update=True)
    backend = MockPrinterBackend(cfg.mock_prints_dir)
    service = PrintBotService(
        cfg,
        downloader=LocalFileDownloader(),
        backend=backend,
        card_messenger=cards,
    )

    replies: list[str] = []
    pdf = create_pdf(tmp_path / "timeout_doc.pdf", pages=2)
    outcome = service.handle_file_message(
        _make_msg(pdf, msg_id="msg_timeout_1", sender="staff_alice"),
        reply_cb=replies.append,
    )
    assert outcome.job is not None
    src = Path(outcome.job.source_path)
    assert src.is_file()

    # Before timeout -> nothing expired
    assert service.expire_timed_out_selections(now=datetime.now(timezone.utc)) == 0
    assert src.is_file()

    # After timeout -> expired, files deleted, fallback text sent since card update failed
    expired = service.expire_timed_out_selections(
        now=datetime.now(timezone.utc) + timedelta(seconds=45)
    )
    assert expired == 1
    assert service.queue.get_by_id(outcome.job.id).status == JobStatus.EXPIRED
    assert not src.exists()
    assert any("超时" in r for r in replies)


def test_v2_restart_recovery_queued_printing_and_awaiting_selection(
    tmp_path: Path,
) -> None:
    """Restart recovery: QUEUED resumes, PRINTING marks FAILED (no reprint!), expired awaiting expires, valid stays."""
    cfg = _make_v2_config(tmp_path, selection_timeout_sec=300)
    queue = JobQueue(cfg.db_path, work_dir=cfg.work_dir)
    now = datetime.now(timezone.utc)

    def _seed_pdf_job(msg_id: str, printer_id: str, printer_name: str):
        job, _ = queue.create_if_absent(
            msg_id=msg_id,
            sender_staff_id="staff_alice",
            file_name=f"{msg_id}.pdf",
            file_ext=".pdf",
            printer_id=printer_id,
            printer_name=printer_name,
        )
        assert job.id is not None
        p = create_pdf(cfg.downloads_dir / f"job_{job.id}" / f"{msg_id}.pdf", pages=1)
        p.parent.mkdir(parents=True, exist_ok=True)
        create_pdf(p, pages=1)
        queue.mark_downloaded(job.id, source_path=p, file_size=p.stat().st_size)
        queue.mark_converted(job.id, converted_path=p, page_count=1, orientation="portrait")
        return job.id, p

    # Prepare directories before creating files
    for idx in range(1, 5):
        (cfg.downloads_dir / f"job_{idx}").mkdir(parents=True, exist_ok=True)

    # Job 1: QUEUED on Printer 2 -> should resume and print
    j_queued, _ = _seed_pdf_job("rec_queued", "2", "Printer_SiteA")
    queue.mark_queued(j_queued, printer_id="2", printer_name="Printer_SiteA")

    # Job 2: PRINTING on Printer 1 -> crashed mid-print -> MUST mark FAILED, NEVER re-print
    j_printing, p_printing = _seed_pdf_job("rec_printing", "1", "Printer_Office")
    queue.mark_queued(j_printing, printer_id="1", printer_name="Printer_Office")
    queue.mark_printing(j_printing)

    # Job 3: AWAITING_SELECTION already expired -> EXPIRED + file cleaned up
    j_exp, p_exp = _seed_pdf_job("rec_await_exp", "1", "Printer_Office")
    queue.mark_awaiting_selection(
        j_exp,
        card_out_track_id="track_exp",
        expires_in_seconds=10,
        now=now - timedelta(seconds=60),
    )

    # Job 4: AWAITING_SELECTION still valid -> kept waiting
    j_valid, p_valid = _seed_pdf_job("rec_await_ok", "1", "Printer_Office")
    queue.mark_awaiting_selection(
        j_valid,
        card_out_track_id="track_valid",
        expires_in_seconds=300,
        now=now,
    )

    # Simulate fresh process restart
    fresh_backend = MockPrinterBackend(cfg.mock_prints_dir)
    fresh_cards = MockCardMessenger()
    restarted = PrintBotService(
        cfg,
        downloader=LocalFileDownloader(),
        backend=fresh_backend,
        card_messenger=fresh_cards,
    )
    restarted.recover_unfinished_jobs(now=now, resume_queued_sync=False)
    restarted.start_workers()
    try:
        assert restarted.wait_for_idle(timeout=5.0)
    finally:
        restarted.stop_workers()

    # Verify all 4 jobs
    assert restarted.queue.get_by_id(j_queued).status == JobStatus.DONE
    assert len(fresh_backend.calls) == 1
    assert fresh_backend.calls[0]["printer_id"] == "2"

    failed_printing = restarted.queue.get_by_id(j_printing)
    assert failed_printing.status == JobStatus.FAILED
    assert "服务重启中断" in (failed_printing.error_message or "")
    assert p_printing.is_file()  # Retained for 24h troubleshooting

    assert restarted.queue.get_by_id(j_exp).status == JobStatus.EXPIRED
    assert not p_exp.exists()

    assert restarted.queue.get_by_id(j_valid).status == JobStatus.AWAITING_SELECTION
    assert p_valid.is_file()


def test_card_unconfigured_and_send_error_degrade_explicitly_to_default_printer(
    tmp_path: Path,
) -> None:
    """Missing template_id or card send failure degrades with explicit text notice to default printer."""
    # Case A: template_id empty
    cfg_no_tpl = _make_v2_config(tmp_path / "case_a", template_id="")
    backend_a = MockPrinterBackend(cfg_no_tpl.mock_prints_dir)
    service_a = PrintBotService(
        cfg_no_tpl,
        downloader=LocalFileDownloader(),
        backend=backend_a,
        card_messenger=MockCardMessenger(),
    )
    service_a.start_workers()
    try:
        replies_a: list[str] = []
        pdf_a = create_pdf(tmp_path / "fallback_a.pdf", pages=2)
        out_a = service_a.handle_file_message(
            _make_msg(pdf_a, msg_id="fb_a", sender="staff_alice"),
            reply_cb=replies_a.append,
        )
        assert service_a.wait_for_idle(timeout=5.0)
        assert len(replies_a) == 1  # No duplicate "已提交到队列" receipt from worker
        assert "选机卡片未配置" in replies_a[0] and "办公室打印机" in replies_a[0]
        assert service_a.queue.get_by_id(out_a.job.id).status == JobStatus.DONE
        assert len(backend_a.calls) == 1
        assert backend_a.calls[0]["printer_id"] == "1"
    finally:
        service_a.stop_workers()

    # Case B: template configured, but card API fails
    cfg_err = _make_v2_config(tmp_path / "case_b", template_id="tpl_ok")
    backend_b = MockPrinterBackend(cfg_err.mock_prints_dir)
    service_b = PrintBotService(
        cfg_err,
        downloader=LocalFileDownloader(),
        backend=backend_b,
        card_messenger=MockCardMessenger(fail_send="DingTalk 500"),
    )
    service_b.start_workers()
    try:
        replies_b: list[str] = []
        pdf_b = create_pdf(tmp_path / "fallback_b.pdf", pages=1)
        out_b = service_b.handle_file_message(
            _make_msg(pdf_b, msg_id="fb_b", sender="staff_bob"),
            reply_cb=replies_b.append,
        )
        assert service_b.wait_for_idle(timeout=5.0)
        assert len(replies_b) == 1  # Exactly one consolidated fallback + queue receipt
        assert "选机卡片发送失败" in replies_b[0] and "办公室打印机" in replies_b[0]
        assert service_b.queue.get_by_id(out_b.job.id).status == JobStatus.DONE
        assert len(backend_b.calls) == 1
    finally:
        service_b.stop_workers()

    # Case C: card fallback succeeds in enqueuing, then print backend fails -> failure receipt IS still sent
    cfg_fail_print = _make_v2_config(tmp_path / "case_c", template_id="tpl_ok")
    backend_c = MockPrinterBackend(cfg_fail_print.mock_prints_dir, fail_with="打印机离线")
    service_c = PrintBotService(
        cfg_fail_print,
        downloader=LocalFileDownloader(),
        backend=backend_c,
        card_messenger=MockCardMessenger(fail_send="DingTalk 500"),
    )
    service_c.start_workers()
    try:
        replies_c: list[str] = []
        pdf_c = create_pdf(tmp_path / "fallback_c.pdf", pages=1)
        out_c = service_c.handle_file_message(
            _make_msg(pdf_c, msg_id="fb_c", sender="staff_bob"),
            reply_cb=replies_c.append,
        )
        assert service_c.wait_for_idle(timeout=5.0)
        assert len(replies_c) == 2
        assert "选机卡片发送失败" in replies_c[0]
        assert "失败" in replies_c[1] and "打印机离线" in replies_c[1]
        assert service_c.queue.get_by_id(out_c.job.id).status == JobStatus.FAILED
    finally:
        service_c.stop_workers()


def test_parse_card_callback_and_dingtalk_card_messenger_http_mock() -> None:
    # 1. Payload with params.action
    payload1 = {
        "userId": "staff_alice",
        "outTrackId": "print_job_12_abcdef123456",
        "content": json.dumps(
            {
                "cardPrivateData": {
                    "actionIds": ["btn_1"],
                    "params": {"action": "print_to:2", "job_id": "12"},
                }
            }
        ),
    }
    ev1 = parse_card_callback_payload(payload1)
    assert ev1 is not None
    assert ev1.clicker_staff_id == "staff_alice"
    assert ev1.action == "print_to:2"
    assert ev1.job_id == 12

    # 2. Payload with actionIds only
    payload2 = {
        "userId": "staff_bob",
        "outTrackId": "print_job_99_deadbeef1234",
        "content": json.dumps({"cardPrivateData": {"actionIds": ["cancel"]}}),
    }
    ev2 = parse_card_callback_payload(payload2)
    assert ev2 is not None
    assert ev2.action == "cancel"
    assert ev2.job_id == 99

    # 3. DingTalkCardMessenger HTTP calls via MockTransport
    calls: list[tuple[str, str, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["x-acs-dingtalk-access-token"] == "tok_test"
        calls.append((request.method, request.url.path, json.loads(request.content)))
        return httpx.Response(200, json={"result": "ok"})

    messenger = DingTalkCardMessenger(
        lambda: "tok_test",
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    track_id = messenger.send_selection_card(
        template_id="tpl_123",
        user_staff_id="staff_alice",
        out_track_id="print_job_1_xyz",
        card_params={"title": "选择打印机", "show_buttons": "true"},
    )
    assert track_id == "print_job_1_xyz"
    assert messenger.update_card(
        out_track_id="print_job_1_xyz",
        card_params={"status_text": "已取消打印", "show_buttons": "false"},
    ) is True

    assert [c[:2] for c in calls] == [
        ("POST", "/v1.0/card/instances"),
        ("POST", "/v1.0/card/instances/deliver"),
        ("PUT", "/v1.0/card/instances"),
    ]
    assert calls[0][2]["callbackType"] == "STREAM"
    assert calls[0][2]["imRobotOpenSpaceModel"]["supportForward"] is False
    assert calls[1][2]["openSpaceId"] == "dtv1.card//IM_ROBOT.staff_alice"


def test_simulate_cli_v2_interactive_two_users_two_printers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """simulate.py --interactive runs end-to-end dual-user dual-printer flow without DingTalk."""
    # Isolate from host's real .env so test never touches real credentials/whitelist
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("ALLOWED_STAFF_IDS", raising=False)
    monkeypatch.delenv("DINGTALK_CARD_TEMPLATE_ID", raising=False)

    cfg_path = tmp_path / "sim_v2.yaml"
    cfg_path.write_text(
        f"""
backend: mock
work_dir: {tmp_path / 'work'}
printers:
  "1":
    display_name: "办公室打印机"
    system_name: "Printer_Office"
  "2":
    display_name: "中登打印机"
    system_name: "Printer_SiteA"
default_printer: "1"
selection_timeout_sec: 300
card:
  enabled: true
  template_id: "sim_tpl"
security:
  allowed_staff_ids: ["staff_alice", "staff_bob"]
""",
        encoding="utf-8",
    )
    pdf_a = create_pdf(tmp_path / "a.pdf", pages=2)
    pdf_b = create_pdf(tmp_path / "b.pdf", pages=1)

    rc_a = simulate.main(
        [
            str(pdf_a),
            "--config",
            str(cfg_path),
            "--sender",
            "staff_alice",
            "--msg-id",
            "sim_v2_a",
            "--interactive",
            "--select",
            "1",
        ]
    )
    out_a = capsys.readouterr().out
    assert rc_a == 0
    assert "办公室打印机" in out_a
    assert '"status": "done"' in out_a
    assert "打印成功" not in out_a

    rc_b = simulate.main(
        [
            str(pdf_b),
            "--config",
            str(cfg_path),
            "--sender",
            "staff_bob",
            "--msg-id",
            "sim_v2_b",
            "--interactive",
            "--select",
            "2",
        ]
    )
    out_b = capsys.readouterr().out
    assert rc_b == 0
    assert "中登打印机" in out_b
    assert '"printer_name": "Printer_SiteA"' in out_b
    assert '"status": "done"' in out_b


def test_richtext_two_pictures_and_one_text_creates_two_jobs_and_two_cards(
    tmp_path: Path,
) -> None:
    """richText payload with 2 pictures + 1 text creates 2 independent jobs & 2 selection cards."""
    import asyncio
    from types import SimpleNamespace

    from app.bot import PrintChatbotHandler, parse_stream_messages
    from app.downloader import DownloadedFile, FileDownloader
    from tests.conftest import create_image

    img1 = create_image(tmp_path / "pic1.jpg", size=(600, 800), img_format="JPEG")
    img2 = create_image(tmp_path / "pic2.jpg", size=(800, 600), img_format="JPEG")
    code_map = {
        "dl_code_pic_1": img1,
        "dl_code_pic_2": img2,
    }

    class _MapDownloader(FileDownloader):
        def download(self, msg, *, job_id, dest_dir, max_bytes):
            src = code_map[msg.download_code]
            job_dir = dest_dir / f"job_{job_id}"
            job_dir.mkdir(parents=True, exist_ok=True)
            fname = f"{msg.file_name}.jpg"
            dst = job_dir / fname
            dst.write_bytes(src.read_bytes())
            return DownloadedFile(local_path=dst, file_size=dst.stat().st_size, file_name=fname)

    payload = {
        "msgId": "msg_rt_multi_001",
        "msgtype": "richText",
        "conversationType": "1",
        "senderStaffId": "staff_alice",
        "senderNick": "Alice",
        "sessionWebhook": "https://example.invalid/webhook",
        "content": {
            "richText": [
                {"text": "帮我把这两张单据打出来"},
                {"downloadCode": "dl_code_pic_1", "type": "picture"},
                {"pictureDownloadCode": "dl_code_pic_2", "type": "picture"},
            ]
        },
    }

    # 1. Parser extracts exactly 2 picture messages with distinct dedup keys
    parsed = parse_stream_messages(payload)
    assert len(parsed) == 2
    assert parsed[0].msg_id == "msg_rt_multi_001#img1"
    assert parsed[1].msg_id == "msg_rt_multi_001#img2"
    assert parsed[0].download_code == "dl_code_pic_1"
    assert parsed[1].download_code == "dl_code_pic_2"

    # 2. Full handler flow -> 2 jobs + 2 selection cards, redelivery deduped cleanly
    cfg = _make_v2_config(tmp_path)
    cards = MockCardMessenger()
    backend = MockPrinterBackend(cfg.mock_prints_dir)
    service = PrintBotService(
        cfg,
        downloader=_MapDownloader(),
        backend=backend,
        card_messenger=cards,
    )
    handler = PrintChatbotHandler(service)
    sent_texts: list[str] = []
    handler.reply_text = lambda text, incoming: sent_texts.append(text)  # type: ignore[method-assign]

    service.start_workers()
    try:
        cb = SimpleNamespace(data=payload)
        asyncio.run(handler.process(cb))

        jobs = service.queue.list_jobs()
        assert len(jobs) == 2
        assert {j.msg_id for j in jobs} == {
            "msg_rt_multi_001#img1",
            "msg_rt_multi_001#img2",
        }
        assert all(j.status == JobStatus.AWAITING_SELECTION for j in jobs)
        assert len(cards.sent_cards) == 2

        # Re-delivering exact same richText callback must be idempotently deduplicated
        asyncio.run(handler.process(cb))
        assert len(service.queue.list_jobs()) == 2
        assert len(cards.sent_cards) == 2

        # Select & confirm Printer 1 for first card and Printer 2 for second card
        c1, c2 = cards.sent_cards[0]["out_track_id"], cards.sent_cards[1]["out_track_id"]
        assert service.handle_card_callback(
            CardCallbackEvent("staff_alice", c1, "print_to:1")
        ).handled is True
        assert service.handle_card_callback(
            CardCallbackEvent("staff_alice", c1, "confirm_print")
        ).handled is True
        assert service.handle_card_callback(
            CardCallbackEvent("staff_alice", c2, "print_to:2")
        ).handled is True
        assert service.handle_card_callback(
            CardCallbackEvent("staff_alice", c2, "confirm_print")
        ).handled is True
        assert service.wait_for_idle(timeout=5.0)
        assert len(backend.calls) == 2
        assert {c["printer_id"] for c in backend.calls} == {"1", "2"}
    finally:
        service.stop_workers()


def test_chat_record_rejection_explains_platform_limit_and_workaround(
    tmp_path: Path,
) -> None:
    """chatRecord (merged forward) is rejected with clear explanation and actionable workaround."""
    import asyncio
    from types import SimpleNamespace

    from app.bot import PrintChatbotHandler

    cfg = _make_v2_config(tmp_path)
    cards = MockCardMessenger()
    backend = MockPrinterBackend(cfg.mock_prints_dir)
    service = PrintBotService(
        cfg,
        downloader=LocalFileDownloader(),
        backend=backend,
        card_messenger=cards,
    )
    handler = PrintChatbotHandler(service)
    replies: list[str] = []
    handler.reply_text = lambda text, incoming: replies.append(text)  # type: ignore[method-assign]

    payload = {
        "msgId": "msg_chat_rec_001",
        "msgtype": "chatRecord",
        "conversationType": "1",
        "senderStaffId": "staff_alice",
        "senderNick": "Alice",
        "sessionWebhook": "https://example.invalid/webhook",
        "content": {"chatRecord": "[]"},
    }
    asyncio.run(handler.process(SimpleNamespace(data=payload)))

    assert len(service.queue.list_jobs()) == 0
    assert len(cards.sent_cards) == 0
    assert len(replies) == 1
    msg = replies[0]
    assert "合并转发" in msg
    assert "摘要" in msg
    assert "钉钉平台限制" in msg
    assert "逐个直接发送" in msg and "单条转发" in msg


def test_dynamic_printer_buttons_scale_with_config_printers(tmp_path: Path) -> None:
    """Card buttons are dynamically generated from config.printers (N printers + 1 cancel), never hardcoded to 2."""
    from app.cards import build_selection_card_params, build_terminal_card_params
    from app.models import PrintJob

    dummy_job = PrintJob(
        id=42,
        msg_id="m_dyn",
        sender_staff_id="staff_alice",
        file_name="测试.pdf",
        file_ext=".pdf",
        file_size=2048,
        page_count=2,
        orientation="portrait",
        printer_id="1",
        printer_name="P1",
        status=JobStatus.CONVERTED,
    )

    # 1 printer -> 1 printer button + 1 cancel = 2 buttons (no btn2_*)
    one_printer = {"1": PrinterConfig("1", "P1", "前台打印机")}
    p1_params = build_selection_card_params(dummy_job, one_printer)
    assert p1_params["printer_count"] == "1"
    assert p1_params["btn1_text"] == "前台打印机"
    assert p1_params["btn1_action"] == "print_to:1"
    assert "btn2_text" not in p1_params
    p1_obj = json.loads(p1_params["sys_full_json_obj"])
    assert len(p1_obj["printerButtons"]) == 1
    assert len(p1_obj["buttons"]) == 2
    assert p1_obj["buttons"][-1]["action"] == "cancel"

    # 3 printers -> 3 printer buttons + 1 cancel = 4 buttons, end-to-end click print_to:3 works with zero code changes
    three_printers = {
        "1": PrinterConfig("1", "Printer_Office", "办公室打印机"),
        "2": PrinterConfig("2", "Printer_SiteA", "中登打印机"),
        "3": PrinterConfig("3", "Finance_Color", "财务彩色打印机"),
    }
    p3_params = build_selection_card_params(dummy_job, three_printers)
    assert p3_params["printer_count"] == "3"
    assert [p3_params[f"btn{i}_text"] for i in (1, 2, 3)] == [
        "办公室打印机",
        "中登打印机",
        "财务彩色打印机",
    ]
    assert [p3_params[f"btn{i}_action"] for i in (1, 2, 3)] == [
        "print_to:1",
        "print_to:2",
        "print_to:3",
    ]
    p3_obj = json.loads(p3_params["sys_full_json_obj"])
    assert len(p3_obj["printerButtons"]) == 3
    assert len(p3_obj["buttons"]) == 4
    assert p3_obj["buttons"][-1] == {"text": "取消打印", "action": "cancel", "kind": "cancel"}

    term_params = build_terminal_card_params(
        dummy_job, three_printers, status_text="已提交到『财务彩色打印机』打印队列，前面还有 0 个任务"
    )
    assert term_params["show_buttons"] == "false"
    assert json.loads(term_params["sys_full_json_obj"]) == {"printerButtons": [], "buttons": []}
    assert term_params["btn3_visible"] == "false"

    # End-to-end service test selecting the 3rd printer
    cfg3 = replace(_make_v2_config(tmp_path), printers=three_printers)
    cards = MockCardMessenger()
    backend = MockPrinterBackend(cfg3.mock_prints_dir)
    service = PrintBotService(
        cfg3,
        downloader=LocalFileDownloader(),
        backend=backend,
        card_messenger=cards,
    )
    service.start_workers()
    try:
        pdf = create_pdf(tmp_path / "color_report.pdf", pages=2)
        outcome = service.handle_file_message(
            _make_msg(pdf, msg_id="msg_3rd_printer", sender="staff_alice")
        )
        assert outcome.card_out_track_id is not None
        sent_params = cards.cards_by_id[outcome.card_out_track_id]["card_params"]
        assert sent_params["printer_count"] == "3"
        assert sent_params["btn3_text"] == "财务彩色打印机"

        cb_sel = service.handle_card_callback(
            CardCallbackEvent("staff_alice", outcome.card_out_track_id, "print_to:3")
        )
        assert cb_sel.handled is True
        cb = service.handle_card_callback(
            CardCallbackEvent("staff_alice", outcome.card_out_track_id, "confirm_print")
        )
        assert cb.handled is True
        assert service.wait_for_idle(timeout=5.0)

        final_job = service.queue.get_by_id(outcome.job.id)
        assert final_job.status == JobStatus.DONE
        assert final_job.printer_id == "3"
        assert final_job.printer_name == "Finance_Color"
        assert len(backend.calls) == 1
        assert backend.calls[0]["printer_name"] == "Finance_Color"
        assert "财务彩色打印机" in cards.cards_by_id[outcome.card_out_track_id]["card_params"]["status_text"]
    finally:
        service.stop_workers()


def test_card_params_include_flow_status_and_content_mirror(tmp_path: Path) -> None:
    """AI card template requires flowStatus='3' and content mirroring body in both selection & terminal states."""
    from app.cards import build_selection_card_params, build_terminal_card_params
    from app.models import PrintJob

    printers = {
        "1": PrinterConfig("1", "Printer_Office", "办公室打印机"),
        "2": PrinterConfig("2", "Printer_SiteA", "中登打印机"),
        "3": PrinterConfig("3", "Printer_SiteB", "碧桂园打印机"),
    }
    job = PrintJob(
        id=88,
        msg_id="m_ai_card",
        sender_staff_id="staff_alice",
        file_name="汇报材料.pdf",
        file_ext=".pdf",
        file_size=51200,
        page_count=5,
        orientation="portrait",
        printer_id="2",
        printer_name="Printer_SiteA",
        status=JobStatus.CONVERTED,
    )

    sel = build_selection_card_params(job, printers, timeout_sec=300)
    assert sel["flowStatus"] == "3"
    assert sel["content"] == sel["body"]
    assert "汇报材料.pdf" in sel["content"]
    assert "5 页" in sel["content"]
    assert sel["show_buttons"] == "true"

    term = build_terminal_card_params(
        job, printers, status_text="已提交到『中登打印机』打印队列，前面还有 0 个任务"
    )
    assert term["flowStatus"] == "3"
    assert term["content"] == term["body"]
    assert term["content"] == sel["content"]
    assert term["show_buttons"] == "false"

    # End-to-end check through PrintBotService + MockCardMessenger
    cfg = _make_v2_config(tmp_path)
    cards = MockCardMessenger()
    service = PrintBotService(
        cfg,
        downloader=LocalFileDownloader(),
        backend=MockPrinterBackend(cfg.mock_prints_dir),
        card_messenger=cards,
    )
    pdf = create_pdf(tmp_path / "ai_card_e2e.pdf", pages=1)
    outcome = service.handle_file_message(
        _make_msg(pdf, msg_id="m_ai_card_e2e", sender="staff_alice")
    )
    assert outcome.card_out_track_id is not None
    sent_params = cards.sent_cards[-1]["card_params"]
    assert sent_params["flowStatus"] == "3"
    assert sent_params["content"] == sent_params["body"]

    cb = service.handle_card_callback(
        CardCallbackEvent("staff_alice", outcome.card_out_track_id, "cancel")
    )
    assert cb.handled is True
    updated_params = cards.updated_cards[-1]["card_params"]
    assert updated_params["flowStatus"] == "3"
    assert updated_params["content"] == updated_params["body"]




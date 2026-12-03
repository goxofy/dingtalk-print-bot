"""Core orchestration service for DingTalk Print Bot (v2: multi-user, per-printer FIFO workers, interactive cards)."""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

from app.audit import AuditLogger
from app.cards import (
    DEFAULT_AWAITING_FLIP_STATUS_TEXT,
    CardError,
    CardMessenger,
    build_awaiting_flip_card_params,
    build_confirm_card_params,
    build_selection_card_params,
    build_terminal_card_params,
    generate_out_track_id,
)
from app.config import AppConfig
from app.downloader import DownloadError, FileDownloader, FileTooLargeError
from app.models import (
    CardCallbackEvent,
    IncomingFileMessage,
    JobStatus,
    PrinterConfig,
    PrintJob,
    PrintOptions,
    PrintResult,
)
from app.pipeline import (
    DocumentPipeline,
    FileSizeExceededError,
    PipelineError,
    UnsupportedFileTypeError,
    WpsConversionError,
)
from app.print_backends import PrintBackendError, PrinterBackend, create_printer_backend
from app.queue import JobQueue

logger = logging.getLogger("dingtalk_print_bot.service")

ReplyCallback = Callable[[str], None]
UserNotifier = Callable[[str, str], None]  # (staff_id, text) -> None


@dataclass
class HandleOutcome:
    """Structured result of handling an incoming file message."""

    accepted: bool
    duplicate: bool = False
    job: Optional[PrintJob] = None
    print_result: Optional[PrintResult] = None
    replies: list[str] = field(default_factory=list)
    rejection_reason: Optional[str] = None
    card_out_track_id: Optional[str] = None
    ahead_count: int = 0


@dataclass
class CardCallbackOutcome:
    """Structured result of handling an interactive card button click."""

    handled: bool
    action: str = ""
    job: Optional[PrintJob] = None
    ahead_count: int = 0
    reason: Optional[str] = None
    duplicate_or_terminal: bool = False
    card_updated: bool = False


class PrinterWorkerPool:
    """Manages one dedicated FIFO worker thread per configured printer."""

    def __init__(
        self,
        printer_ids: list[str],
        claim_fn: Callable[[str], Optional[PrintJob]],
        execute_fn: Callable[[PrintJob], HandleOutcome],
    ) -> None:
        self._claim_fn = claim_fn
        self._execute_fn = execute_fn
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._events: dict[str, threading.Event] = {}
        self._threads: dict[str, threading.Thread] = {}
        self._active_printers: set[str] = set()
        self._started = False
        for pid in printer_ids:
            self._events[pid] = threading.Event()

    @property
    def is_running(self) -> bool:
        return self._started and not self._stop_event.is_set()

    def start(self) -> None:
        with self._lock:
            if self._started:
                return
            self._stop_event.clear()
            self._started = True
            for pid in list(self._events.keys()):
                self._spawn_worker_locked(pid)

    def _spawn_worker_locked(self, printer_id: str) -> None:
        if printer_id in self._threads and self._threads[printer_id].is_alive():
            return
        if printer_id not in self._events:
            self._events[printer_id] = threading.Event()
        self._events[printer_id].set()  # Scan SQLite on startup for recovered QUEUED jobs
        t = threading.Thread(
            target=self._worker_loop,
            args=(printer_id,),
            name=f"printer-worker-{printer_id}",
            daemon=True,
        )
        self._threads[printer_id] = t
        t.start()

    def notify(self, printer_id: str) -> None:
        with self._lock:
            if not self._started:
                return
            if printer_id not in self._events:
                self._events[printer_id] = threading.Event()
            self._spawn_worker_locked(printer_id)
            self._events[printer_id].set()

    def notify_all(self) -> None:
        with self._lock:
            if not self._started:
                return
            for pid in list(self._events.keys()):
                self._spawn_worker_locked(pid)
                self._events[pid].set()

    def stop(self, timeout: float = 5.0) -> None:
        with self._lock:
            if not self._started:
                return
            self._stop_event.set()
            for ev in self._events.values():
                ev.set()
            threads = list(self._threads.values())
            self._started = False
        for t in threads:
            t.join(timeout=timeout)

    def has_active_work(self) -> bool:
        with self._lock:
            return bool(self._active_printers)

    def _worker_loop(self, printer_id: str) -> None:
        ev = self._events[printer_id]
        while not self._stop_event.is_set():
            ev.clear()
            while not self._stop_event.is_set():
                job = self._claim_fn(printer_id)
                if job is None:
                    break
                with self._lock:
                    self._active_printers.add(printer_id)
                try:
                    self._execute_fn(job)
                except Exception as exc:
                    logger.exception(
                        "打印机 %s worker 执行任务 #%s 发生未预期异常: %s",
                        printer_id,
                        job.id,
                        exc,
                    )
                finally:
                    with self._lock:
                        self._active_printers.discard(printer_id)
            ev.wait(timeout=0.5)


class PrintBotService:
    """Coordinates security checks, deduplication, download, conversion, selection cards, and FIFO printing."""

    def __init__(
        self,
        config: AppConfig,
        *,
        downloader: FileDownloader,
        backend: Optional[PrinterBackend] = None,
        queue: Optional[JobQueue] = None,
        pipeline: Optional[DocumentPipeline] = None,
        audit: Optional[AuditLogger] = None,
        card_messenger: Optional[CardMessenger] = None,
        user_notifier: Optional[UserNotifier] = None,
    ) -> None:
        self.config = config
        self.config.ensure_directories()
        self.downloader = downloader
        self.backend = backend or create_printer_backend(config)
        self.queue = queue or JobQueue(config.db_path, work_dir=config.work_dir)
        self.pipeline = pipeline or DocumentPipeline(
            config.limits,
            wps_remote=config.wps_remote,
        )
        self.audit = audit or AuditLogger(config.logs_dir)
        self.card_messenger = card_messenger
        self.user_notifier = user_notifier

        self._reply_cbs_lock = threading.Lock()
        self._job_reply_cbs: dict[int, ReplyCallback] = {}
        self._suppress_worker_submitted_reply: set[int] = set()

        self._workers = PrinterWorkerPool(
            printer_ids=list(self.config.printers.keys()),
            claim_fn=self.queue.claim_next_queued_job,
            execute_fn=self._execute_claimed_job,
        )

    @property
    def workers_running(self) -> bool:
        return self._workers.is_running

    def start_workers(self) -> None:
        """Start one dedicated FIFO worker thread per configured printer."""
        self._workers.start()

    def stop_workers(self, timeout: float = 5.0) -> None:
        """Gracefully stop all printer worker threads."""
        self._workers.stop(timeout=timeout)

    def wait_for_idle(self, timeout: float = 10.0) -> bool:
        """Wait until all queued/printing jobs are finished (useful for tests/CLI)."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            pending = sum(
                self.queue.count_ahead_jobs(pid) for pid in self.config.printers
            )
            if pending == 0 and not self._workers.has_active_work():
                return True
            time.sleep(0.02)
        return False

    def _register_reply_cb(self, job_id: int, reply_cb: Optional[ReplyCallback]) -> None:
        if reply_cb is None:
            return
        with self._reply_cbs_lock:
            self._job_reply_cbs[job_id] = reply_cb

    def _get_reply_cb(self, job_id: int) -> Optional[ReplyCallback]:
        with self._reply_cbs_lock:
            return self._job_reply_cbs.get(job_id)

    def _pop_reply_cb(self, job_id: int) -> Optional[ReplyCallback]:
        with self._reply_cbs_lock:
            return self._job_reply_cbs.pop(job_id, None)

    def _mark_suppress_worker_submitted(self, job_id: int) -> None:
        with self._reply_cbs_lock:
            self._suppress_worker_submitted_reply.add(job_id)

    def _pop_suppress_worker_submitted(self, job_id: int) -> bool:
        with self._reply_cbs_lock:
            if job_id in self._suppress_worker_submitted_reply:
                self._suppress_worker_submitted_reply.remove(job_id)
                return True
            return False

    @staticmethod
    def _clean_receipt_text(text: str) -> str:
        """Trim leading/trailing whitespace and drop trailing/duplicate blank lines in text receipts."""
        lines = [line.rstrip() for line in str(text or "").strip().splitlines() if line.strip()]
        return "\n".join(lines)

    def _notify_job_user(
        self,
        job: PrintJob,
        text: str,
        *,
        replies: Optional[list[str]] = None,
        reply_cb: Optional[ReplyCallback] = None,
        pop_cb: bool = False,
    ) -> None:
        clean_text = self._clean_receipt_text(text)
        if replies is not None:
            replies.append(clean_text)
        cb = reply_cb
        if cb is None and job.id is not None:
            cb = self._pop_reply_cb(job.id) if pop_cb else self._get_reply_cb(job.id)
        if cb is not None:
            try:
                cb(clean_text)
                return
            except Exception as exc:
                logger.error("通过会话回执通知用户失败: %s", exc)
        if self.user_notifier is not None:
            try:
                self.user_notifier(job.sender_staff_id, clean_text)
            except Exception as exc:
                logger.error("通过主动通知通道提醒用户失败: %s", exc)

    def _emit_reply(
        self,
        text: str,
        replies: list[str],
        reply_cb: Optional[ReplyCallback],
    ) -> None:
        clean_text = self._clean_receipt_text(text)
        replies.append(clean_text)
        if reply_cb is not None:
            try:
                reply_cb(clean_text)
            except Exception as exc:
                logger.error("发送钉钉回执失败: %s", exc)

    def _is_v2_decoupled_mode(self) -> bool:
        """Use v2 decoupled selection/queue mode when card messenger or workers are active."""
        return self.card_messenger is not None or self.workers_running

    def handle_file_message(
        self,
        msg: IncomingFileMessage,
        *,
        reply_cb: Optional[ReplyCallback] = None,
    ) -> HandleOutcome:
        """Process a single incoming file/image message."""
        replies: list[str] = []

        # 1. Single-chat enforcement
        if msg.conversation_type != "1":
            reason = "仅支持与机器人单聊发送文件打印，暂不支持群聊收文件。"
            self._emit_reply(f"⚠️ {reason}", replies, reply_cb)
            self.audit.record(
                msg_id=msg.msg_id,
                sender_staff_id=msg.sender_staff_id,
                file_name=msg.file_name,
                page_count=0,
                printer_id=self.config.default_printer,
                printer_name="",
                result="rejected_group_chat",
                detail=reason,
            )
            return HandleOutcome(
                accepted=False,
                replies=replies,
                rejection_reason=reason,
            )

        # 2. Sender staffId whitelist enforcement
        if not msg.sender_staff_id or msg.sender_staff_id not in self.config.allowed_staff_ids:
            reason = "您的账号不在允许打印的白名单内，本次打印请求已被拒绝。"
            self._emit_reply(
                f"⚠️ 权限告警：{reason}（staffId={msg.sender_staff_id or '未知'}）",
                replies,
                reply_cb,
            )
            self.audit.record(
                msg_id=msg.msg_id,
                sender_staff_id=msg.sender_staff_id or "unknown",
                file_name=msg.file_name,
                page_count=0,
                printer_id=self.config.default_printer,
                printer_name="",
                result="rejected_unauthorized",
                detail=reason,
            )
            return HandleOutcome(
                accepted=False,
                replies=replies,
                rejection_reason=reason,
            )

        printer = self.config.get_printer(msg.printer_id)

        # 3. Early extension & size-hint validation before downloading
        try:
            early_ext = self.pipeline.validate_extension(msg.file_name)
        except WpsConversionError as exc:
            reason = str(exc)
            self._emit_reply(
                f"❌ 处理《{msg.file_name}》失败：{reason}",
                replies,
                reply_cb,
            )
            self.audit.record(
                msg_id=msg.msg_id,
                sender_staff_id=msg.sender_staff_id,
                file_name=msg.file_name,
                page_count=0,
                printer_id=printer.printer_id,
                printer_name=printer.system_name,
                result="rejected_office_disabled",
                detail=reason,
            )
            return HandleOutcome(
                accepted=False,
                replies=replies,
                rejection_reason=reason,
            )
        except UnsupportedFileTypeError as exc:
            reason = str(exc)
            self._emit_reply(
                f"❌ 拒绝打印《{msg.file_name}》：{reason}",
                replies,
                reply_cb,
            )
            self.audit.record(
                msg_id=msg.msg_id,
                sender_staff_id=msg.sender_staff_id,
                file_name=msg.file_name,
                page_count=0,
                printer_id=printer.printer_id,
                printer_name=printer.system_name,
                result="rejected_unsupported_type",
                detail=reason,
            )
            return HandleOutcome(
                accepted=False,
                replies=replies,
                rejection_reason=reason,
            )

        if (
            msg.file_size_hint is not None
            and msg.file_size_hint > self.config.limits.max_file_size_bytes
        ):
            reason = (
                f"文件大小 {msg.file_size_hint / (1024 * 1024):.2f}MB "
                f"超过上限 {self.config.limits.max_file_size_mb}MB"
            )
            self._emit_reply(
                f"❌ 拒绝打印《{msg.file_name}》：{reason}",
                replies,
                reply_cb,
            )
            self.audit.record(
                msg_id=msg.msg_id,
                sender_staff_id=msg.sender_staff_id,
                file_name=msg.file_name,
                page_count=0,
                printer_id=printer.printer_id,
                printer_name=printer.system_name,
                result="rejected_file_too_large",
                detail=reason,
            )
            return HandleOutcome(
                accepted=False,
                replies=replies,
                rejection_reason=reason,
            )

        # 4. SQLite msgId deduplication (received state)
        job, created = self.queue.create_if_absent(
            msg_id=msg.msg_id,
            sender_staff_id=msg.sender_staff_id,
            file_name=msg.file_name,
            file_ext=early_ext,
            printer_id=printer.printer_id,
            printer_name=printer.system_name,
            download_code=msg.download_code,
            file_size=msg.file_size_hint or 0,
        )
        if not created:
            logger.info(
                "忽略重复消息 msg_id=%s (现有任务 #%s, 状态=%s)",
                msg.msg_id,
                job.id,
                job.status.value,
            )
            self.audit.record(
                msg_id=msg.msg_id,
                sender_staff_id=msg.sender_staff_id,
                file_name=job.file_name,
                page_count=job.page_count,
                printer_id=job.printer_id,
                printer_name=job.printer_name,
                result="duplicate_ignored",
            )
            return HandleOutcome(
                accepted=True,
                duplicate=True,
                job=job,
                replies=replies,
            )

        assert job.id is not None
        self._register_reply_cb(job.id, reply_cb)

        # 5. Immediate download (downloadCode expires quickly; never batch)
        try:
            downloaded = self.downloader.download(
                msg,
                job_id=job.id,
                dest_dir=self.config.downloads_dir,
                max_bytes=self.config.limits.max_file_size_bytes,
            )
            detected_ext = downloaded.local_path.suffix.lower() or early_ext
            job = self.queue.mark_downloaded(
                job.id,
                source_path=downloaded.local_path,
                file_size=downloaded.file_size,
                file_name=downloaded.file_name,
                file_ext=detected_ext,
            )
        except FileTooLargeError as exc:
            reason = str(exc)
            job = self.queue.mark_failed(
                job.id,
                error_message=reason,
                delete_after_seconds=self.config.retention.failed_delete_seconds,
            )
            self._emit_reply(
                f"❌ 拒绝打印《{msg.file_name}》：{reason}",
                replies,
                reply_cb,
            )
            self.audit.record(
                msg_id=msg.msg_id,
                sender_staff_id=msg.sender_staff_id,
                file_name=job.file_name,
                page_count=0,
                printer_id=printer.printer_id,
                printer_name=printer.system_name,
                result="rejected_file_too_large",
                detail=reason,
            )
            return HandleOutcome(
                accepted=False,
                job=job,
                replies=replies,
                rejection_reason=reason,
            )
        except DownloadError as exc:
            reason = str(exc)
            job = self.queue.mark_failed(
                job.id,
                error_message=reason,
                delete_after_seconds=self.config.retention.failed_delete_seconds,
            )
            self._emit_reply(
                f"❌ 下载《{msg.file_name}》失败：{reason}",
                replies,
                reply_cb,
            )
            self.audit.record(
                msg_id=msg.msg_id,
                sender_staff_id=msg.sender_staff_id,
                file_name=job.file_name,
                page_count=0,
                printer_id=printer.printer_id,
                printer_name=printer.system_name,
                result="failed_download",
                detail=reason,
            )
            return HandleOutcome(
                accepted=False,
                job=job,
                replies=replies,
                rejection_reason=reason,
            )

        return self._process_downloaded_job(
            job,
            replies=replies,
            reply_cb=reply_cb,
            explicit_printer_id=msg.printer_id,
        )

    def _process_downloaded_job(
        self,
        job: PrintJob,
        *,
        replies: list[str],
        reply_cb: Optional[ReplyCallback] = None,
        explicit_printer_id: Optional[str] = None,
    ) -> HandleOutcome:
        """Convert document, then either dispatch interactive selection card (v2) or print."""
        assert job.id is not None
        printer = self.config.get_printer(job.printer_id)

        # 6. Format validation, PDF page count / image->A4 PDF / WPS Office->PDF conversion
        if job.status == JobStatus.DOWNLOADED:
            if not job.source_path:
                reason = "任务缺少本地原件路径，无法继续处理"
                job = self.queue.mark_failed(
                    job.id,
                    error_message=reason,
                    delete_after_seconds=self.config.retention.failed_delete_seconds,
                )
                self._emit_reply(
                    f"❌ 处理《{job.file_name}》失败：{reason}",
                    replies,
                    reply_cb,
                )
                return HandleOutcome(
                    accepted=False, job=job, replies=replies, rejection_reason=reason
                )

            try:
                conv = self.pipeline.process_file(
                    source_path=Path(job.source_path),
                    output_dir=self.config.converted_dir,
                    options=self.config.print_defaults,
                    job_id=job.id,
                )
                job = self.queue.mark_converted(
                    job.id,
                    converted_path=conv.pdf_path,
                    page_count=conv.page_count,
                    orientation=conv.orientation.value,
                    file_ext=conv.detected_ext,
                )
            except (UnsupportedFileTypeError, FileSizeExceededError) as exc:
                reason = str(exc)
                job = self.queue.mark_failed(
                    job.id,
                    error_message=reason,
                    delete_after_seconds=self.config.retention.failed_delete_seconds,
                )
                self._emit_reply(
                    f"❌ 拒绝打印《{job.file_name}》：{reason}",
                    replies,
                    reply_cb,
                )
                self.audit.record(
                    msg_id=job.msg_id,
                    sender_staff_id=job.sender_staff_id,
                    file_name=job.file_name,
                    page_count=0,
                    printer_id=printer.printer_id,
                    printer_name=printer.system_name,
                    result="rejected_validation",
                    detail=reason,
                )
                return HandleOutcome(
                    accepted=False,
                    job=job,
                    replies=replies,
                    rejection_reason=reason,
                )
            except PipelineError as exc:
                reason = str(exc)
                job = self.queue.mark_failed(
                    job.id,
                    error_message=reason,
                    delete_after_seconds=self.config.retention.failed_delete_seconds,
                )
                self._emit_reply(
                    f"❌ 处理《{job.file_name}》失败：{reason}。原件已保留 24 小时以便排查。",
                    replies,
                    reply_cb,
                )
                self.audit.record(
                    msg_id=job.msg_id,
                    sender_staff_id=job.sender_staff_id,
                    file_name=job.file_name,
                    page_count=0,
                    printer_id=printer.printer_id,
                    printer_name=printer.system_name,
                    result="failed_pipeline",
                    detail=reason,
                )
                return HandleOutcome(
                    accepted=False,
                    job=job,
                    replies=replies,
                    rejection_reason=reason,
                )

        # v2 decoupled path: send interactive selection card or explicit fallback enqueue
        if self._is_v2_decoupled_mode() and job.status == JobStatus.CONVERTED:
            return self._dispatch_v2_after_conversion(
                job,
                replies=replies,
                reply_cb=reply_cb,
                explicit_printer_id=explicit_printer_id,
            )

        # v1 synchronous direct path (preserves baseline tests when workers/card_messenger are absent)
        return self._execute_sync_direct(job, replies=replies, reply_cb=reply_cb)

    def _prepare_fallback_job_options(
        self,
        job: PrintJob,
        default_printer: PrinterConfig,
    ) -> tuple[PrintJob, str]:
        """Apply default printer's own default options for unattended direct fallback (never triggers manual duplex)."""
        assert job.id is not None
        fb_color = default_printer.default_color
        effective_color = fb_color if (fb_color != "color" or default_printer.supports_color) else "bw"
        color_fallback = fb_color == "color" and not default_printer.supports_color
        fb_duplex = default_printer.default_duplex
        # Guard: unattended direct fallback must never stall in manual-duplex AWAITING_FLIP
        if default_printer.duplex == "manual" and fb_duplex == "duplex":
            fb_duplex = "simplex"
        updated_job = self.queue.update_effective_print_settings(
            job.id,
            color_mode=fb_color,
            duplex=fb_duplex,
            effective_color=effective_color,
            color_fallback=color_fallback,
            duplex_phase="none",
        )
        color_label = "彩色" if effective_color == "color" else "黑白"
        if fb_duplex == "duplex" and default_printer.duplex == "auto":
            duplex_label = "自动双面"
        else:
            duplex_label = "单面（降级直打不触发手动双面）"
        return updated_job, f"，{color_label} · {duplex_label}"

    def _dispatch_v2_after_conversion(
        self,
        job: PrintJob,
        *,
        replies: list[str],
        reply_cb: Optional[ReplyCallback] = None,
        explicit_printer_id: Optional[str] = None,
    ) -> HandleOutcome:
        """After conversion in v2/v3.1 mode: send selection card, or explicitly fall back to default printer."""
        assert job.id is not None

        # If caller explicitly disabled cards or pre-selected a printer, enqueue directly
        if not self.config.card.enabled or explicit_printer_id is not None:
            target_printer = self.config.get_printer(explicit_printer_id or job.printer_id)
            return self._enqueue_job_and_notify(
                job,
                printer=target_printer,
                replies=replies,
                reply_cb=reply_cb,
                audit_result="enqueued_direct",
            )

        # Card enabled, but template_id not configured -> explicit degradation to default printer
        # Non-card direct fallback uses default printer's default options (never triggers manual duplex)
        if not self.config.card.has_template or self.card_messenger is None:
            default_printer = self.config.get_printer(self.config.default_printer)
            job, option_note = self._prepare_fallback_job_options(job, default_printer)
            return self._enqueue_job_and_notify(
                job,
                printer=default_printer,
                replies=replies,
                reply_cb=reply_cb,
                prefix_notice="⚠️ 选机卡片未配置，已按默认打印机提交。",
                option_note=option_note,
                audit_result="card_fallback_unconfigured",
            )

        # Send interactive selection card (Step 1) and return immediately (decoupled from printing)
        out_track_id = generate_out_track_id(job.id)
        card_params = build_selection_card_params(
            job,
            self.config.printers,
            timeout_sec=self.config.selection_timeout_sec,
        )
        try:
            actual_track_id = self.card_messenger.send_selection_card(
                template_id=self.config.card.template_id,
                user_staff_id=job.sender_staff_id,
                out_track_id=out_track_id,
                card_params=card_params,
            )
            job = self.queue.mark_awaiting_selection(
                job.id,
                card_out_track_id=actual_track_id or out_track_id,
                expires_in_seconds=self.config.selection_timeout_sec,
            )
            self.audit.record(
                msg_id=job.msg_id,
                sender_staff_id=job.sender_staff_id,
                file_name=job.file_name,
                page_count=job.page_count,
                printer_id=job.printer_id,
                printer_name=job.printer_name,
                result="awaiting_selection",
                detail=f"card={job.card_out_track_id}",
            )
            return HandleOutcome(
                accepted=True,
                job=job,
                replies=replies,
                card_out_track_id=job.card_out_track_id,
            )
        except CardError as exc:
            logger.warning(
                "发送选机卡片失败，降级按默认打印机提交 job_id=%s err=%s",
                job.id,
                exc,
            )
            default_printer = self.config.get_printer(self.config.default_printer)
            job, option_note = self._prepare_fallback_job_options(job, default_printer)
            return self._enqueue_job_and_notify(
                job,
                printer=default_printer,
                replies=replies,
                reply_cb=reply_cb,
                prefix_notice="⚠️ 选机卡片发送失败，已按默认打印机提交。",
                option_note=option_note,
                audit_result="card_fallback_send_error",
                audit_detail=str(exc),
            )

    @staticmethod
    def _resolve_options_for_printer(
        job: PrintJob,
        printer: PrinterConfig,
    ) -> tuple[str, bool, str]:
        """Resolve (effective_color, color_fallback, duplex_phase) against target printer capabilities."""
        if job.color_mode == "color":
            if printer.supports_color:
                effective_color = "color"
                color_fallback = False
            else:
                effective_color = "bw"
                color_fallback = True
        else:
            effective_color = "bw"
            color_fallback = False

        if job.duplex == "duplex":
            if printer.duplex == "auto":
                duplex_phase = "none"
            elif printer.duplex == "manual":
                if job.page_count <= 1:
                    duplex_phase = "single_page_skip"
                else:
                    duplex_phase = "odd_queued"
            else:
                duplex_phase = "none"
        else:
            duplex_phase = "none"

        return effective_color, color_fallback, duplex_phase

    @staticmethod
    def _format_option_summary(job: PrintJob, printer: PrinterConfig) -> tuple[str, str]:
        """Return (option_desc, fallback_suffix) for receipts and card updates."""
        color_label = "彩色" if job.effective_color == "color" else "黑白"
        if job.duplex == "duplex" and printer.duplex == "auto":
            duplex_label = "自动双面"
        elif job.duplex_phase == "single_page_skip":
            duplex_label = "单面，单页，无需翻纸"
        elif job.duplex_phase in ("odd_queued", "odd_done", "even_queued", "even_done"):
            duplex_label = "手动双面"
        else:
            duplex_label = "单面"
        fallback_suffix = (
            "（该打印机不支持彩色，已按黑白打印）" if job.color_fallback else ""
        )
        return f"{color_label} · {duplex_label}", fallback_suffix

    def _build_print_options_for_job(
        self,
        job: PrintJob,
        printer: PrinterConfig,
        *,
        use_legacy_defaults: bool = False,
    ) -> PrintOptions:
        if use_legacy_defaults:
            return self.config.print_defaults

        is_auto_duplex = job.duplex == "duplex" and printer.duplex == "auto"
        page_set: Optional[str] = None
        if job.duplex_phase == "odd_queued":
            page_set = "odd"
        elif job.duplex_phase == "even_queued":
            page_set = "even"

        return PrintOptions(
            paper=self.config.print_defaults.paper,
            copies=self.config.print_defaults.copies,
            duplex=is_auto_duplex,
            auto_rotate=self.config.print_defaults.auto_rotate,
            fit=self.config.print_defaults.fit,
            color_mode=job.effective_color or "bw",
            page_set=page_set,
        )

    def _enqueue_job_and_notify(
        self,
        job: PrintJob,
        *,
        printer,
        replies: list[str],
        reply_cb: Optional[ReplyCallback],
        prefix_notice: str = "",
        option_note: str = "",
        audit_result: str = "enqueued",
        audit_detail: Optional[str] = None,
    ) -> HandleOutcome:
        assert job.id is not None
        ahead = self.queue.count_ahead_jobs(printer.printer_id, exclude_job_id=job.id)
        job = self.queue.mark_queued(
            job.id,
            printer_id=printer.printer_id,
            printer_name=printer.system_name,
        )
        receipt = (
            f"{prefix_notice}已提交到{printer.format_queue_target()}打印队列"
            f"（《{job.file_name}》，共 {job.page_count} 页{option_note}），前面还有 {ahead} 个任务"
        )
        self._emit_reply(receipt, replies, reply_cb)
        self.audit.record(
            msg_id=job.msg_id,
            sender_staff_id=job.sender_staff_id,
            file_name=job.file_name,
            page_count=job.page_count,
            printer_id=printer.printer_id,
            printer_name=printer.system_name,
            result=audit_result,
            detail=audit_detail,
        )
        if self.workers_running:
            # Enqueue receipt (including any card-fallback notice) has already been sent;
            # suppress duplicate "已提交到打印队列" text from the background worker.
            self._mark_suppress_worker_submitted(job.id)
            self._workers.notify(printer.printer_id)
            return HandleOutcome(
                accepted=True,
                job=job,
                replies=replies,
                ahead_count=ahead,
            )

        # Workers not started: execute immediately so callers without background threads still complete
        claimed = self.queue.mark_printing(job.id)
        return self._execute_claimed_job(
            claimed,
            replies=replies,
            reply_cb=reply_cb,
            emit_submitted_reply=False,
        )

    def handle_card_callback(
        self,
        event: CardCallbackEvent,
        *,
        now: Optional[datetime] = None,
    ) -> CardCallbackOutcome:
        """Handle a user clicking a button on a printer-selection interactive card."""
        job: Optional[PrintJob] = None
        if event.out_track_id:
            job = self.queue.get_by_card_out_track_id(event.out_track_id)
        if job is None and event.job_id is not None:
            job = self.queue.get_by_id(event.job_id)

        if job is None or job.id is None:
            logger.warning(
                "收到未知任务的卡片回调 out_track_id=%s job_id=%s",
                event.out_track_id,
                event.job_id,
            )
            return CardCallbackOutcome(
                handled=False,
                action=event.action,
                reason="job_not_found",
            )

        # Ownership verification: prevent clicking another user's card
        if not event.clicker_staff_id or event.clicker_staff_id != job.sender_staff_id:
            logger.warning(
                "拒绝非任务归属人的卡片操作 job_id=%s clicker=%s owner=%s",
                job.id,
                event.clicker_staff_id,
                job.sender_staff_id,
            )
            self.audit.record(
                msg_id=job.msg_id,
                sender_staff_id=event.clicker_staff_id or "unknown",
                file_name=job.file_name,
                page_count=job.page_count,
                printer_id=job.printer_id,
                printer_name=job.printer_name,
                result="card_callback_unauthorized",
                detail=f"owner={job.sender_staff_id},action={event.action}",
            )
            return CardCallbackOutcome(
                handled=False,
                action=event.action,
                job=job,
                reason="unauthorized",
            )

        action = event.action.strip()
        current_dt = now or datetime.now(timezone.utc)
        if current_dt.tzinfo is None:
            current_dt = current_dt.replace(tzinfo=timezone.utc)

        # --- Stage: AWAITING_FLIP (manual duplex phase 2 continue or cancel) ---
        if job.status == JobStatus.AWAITING_FLIP:
            if job.flip_expires_at and job.flip_expires_at <= current_dt.isoformat():
                expired_job, transitioned = self.queue.expire_if_awaiting_flip(
                    job.id,
                    delete_after_seconds=0,
                    now=current_dt,
                )
                if transitioned and expired_job is not None:
                    self.queue.cleanup_expired_files(now=current_dt)
                    self._update_card_terminal(
                        expired_job, status_text="手动双面超时，偶数页未打印"
                    )
                    self._notify_job_user(
                        expired_job,
                        f"⏰《{expired_job.file_name}》手动双面已超时（30 分钟未继续），偶数页未打印，任务已自动取消。",
                        pop_cb=True,
                    )
                    self.audit.record(
                        msg_id=expired_job.msg_id,
                        sender_staff_id=expired_job.sender_staff_id,
                        file_name=expired_job.file_name,
                        page_count=expired_job.page_count,
                        printer_id=expired_job.printer_id,
                        printer_name=expired_job.printer_name,
                        result="manual_duplex_expired",
                    )
                    job = expired_job
                return CardCallbackOutcome(
                    handled=False,
                    action=action,
                    job=job,
                    duplicate_or_terminal=True,
                    reason="expired",
                )

            if action == "cancel":
                updated_job, transitioned = self.queue.cancel_if_awaiting(
                    job.id,
                    delete_after_seconds=0,
                    now=current_dt,
                )
                if not transitioned or updated_job is None:
                    return CardCallbackOutcome(
                        handled=False,
                        action=action,
                        job=updated_job or job,
                        duplicate_or_terminal=True,
                        reason="already_handled",
                    )
                self.queue.cleanup_expired_files(now=current_dt)
                card_updated = self._update_card_terminal(
                    updated_job, status_text="已取消打印（偶数页未打印）"
                )
                if not card_updated:
                    self._notify_job_user(
                        updated_job,
                        f"已取消打印《{updated_job.file_name}》（偶数页未打印）。",
                        pop_cb=True,
                    )
                else:
                    self._pop_reply_cb(job.id)
                self.audit.record(
                    msg_id=updated_job.msg_id,
                    sender_staff_id=updated_job.sender_staff_id,
                    file_name=updated_job.file_name,
                    page_count=updated_job.page_count,
                    printer_id=updated_job.printer_id,
                    printer_name=updated_job.printer_name,
                    result="cancelled_during_flip",
                )
                return CardCallbackOutcome(
                    handled=True,
                    action=action,
                    job=updated_job,
                    card_updated=card_updated,
                )

            if action == "manual_duplex_continue":
                updated_job, transitioned, ahead = (
                    self.queue.continue_manual_duplex_if_awaiting_flip(
                        job.id, now=current_dt
                    )
                )
                if not transitioned or updated_job is None:
                    return CardCallbackOutcome(
                        handled=False,
                        action=action,
                        job=updated_job or job,
                        duplicate_or_terminal=True,
                        reason="already_handled",
                    )
                printer = self.config.get_printer(updated_job.printer_id)
                card_text = (
                    f"偶数页已提交到{printer.format_queue_target()}打印队列，前面还有 {ahead} 个任务"
                )
                card_updated = self._update_card_terminal(
                    updated_job, status_text=card_text
                )
                self.audit.record(
                    msg_id=updated_job.msg_id,
                    sender_staff_id=updated_job.sender_staff_id,
                    file_name=updated_job.file_name,
                    page_count=updated_job.page_count,
                    printer_id=printer.printer_id,
                    printer_name=printer.system_name,
                    result="manual_duplex_even_enqueued",
                    detail=f"ahead={ahead}",
                )
                if self.workers_running:
                    self._workers.notify(printer.printer_id)
                return CardCallbackOutcome(
                    handled=True,
                    action=action,
                    job=updated_job,
                    ahead_count=ahead,
                    card_updated=card_updated,
                )

            logger.warning(
                "忽略错阶段卡片回调 job_id=%s status=%s action=%s",
                job.id,
                job.status.value,
                action,
            )
            return CardCallbackOutcome(
                handled=False,
                action=action,
                job=job,
                duplicate_or_terminal=True,
                reason=f"invalid_action_in_awaiting_flip:{action}",
            )

        # Idempotent handling for repeated clicks or already-terminal / queued jobs
        if job.status not in (JobStatus.AWAITING_SELECTION, JobStatus.AWAITING_CONFIRM):
            return CardCallbackOutcome(
                handled=False,
                action=action,
                job=job,
                duplicate_or_terminal=True,
                reason=f"already_{job.status.value}",
            )

        # Shared 5-minute expiration check across both Step 1 (AWAITING_SELECTION) and Step 2 (AWAITING_CONFIRM)
        if job.selection_expires_at and job.selection_expires_at <= current_dt.isoformat():
            expired_job, transitioned = self.queue.expire_if_awaiting(
                job.id,
                delete_after_seconds=0,
                now=current_dt,
            )
            if transitioned and expired_job is not None:
                self.queue.cleanup_expired_files(now=current_dt)
                card_updated = self._update_card_terminal(
                    expired_job, status_text="已超时取消"
                )
                if not card_updated:
                    self._notify_job_user(
                        expired_job,
                        f"⏰《{expired_job.file_name}》选机已超时，已自动取消。",
                        pop_cb=True,
                    )
                self.audit.record(
                    msg_id=expired_job.msg_id,
                    sender_staff_id=expired_job.sender_staff_id,
                    file_name=expired_job.file_name,
                    page_count=expired_job.page_count,
                    printer_id=expired_job.printer_id,
                    printer_name=expired_job.printer_name,
                    result="selection_expired",
                )
                job = expired_job
            return CardCallbackOutcome(
                handled=False,
                action=action,
                job=job,
                duplicate_or_terminal=True,
                reason="expired",
            )

        # Cancel action is valid in both Step 1 (AWAITING_SELECTION) and Step 2 (AWAITING_CONFIRM)
        if action == "cancel":
            updated_job, transitioned = self.queue.cancel_if_awaiting(
                job.id,
                delete_after_seconds=0,
                now=current_dt,
            )
            if not transitioned or updated_job is None:
                return CardCallbackOutcome(
                    handled=False,
                    action=action,
                    job=updated_job or job,
                    duplicate_or_terminal=True,
                    reason="already_handled",
                )
            self.queue.cleanup_expired_files(now=current_dt)
            card_updated = self._update_card_terminal(
                updated_job, status_text="已取消打印"
            )
            if not card_updated:
                self._notify_job_user(
                    updated_job,
                    f"已取消打印《{updated_job.file_name}》。",
                    pop_cb=True,
                )
            else:
                self._pop_reply_cb(job.id)
            self.audit.record(
                msg_id=updated_job.msg_id,
                sender_staff_id=updated_job.sender_staff_id,
                file_name=updated_job.file_name,
                page_count=updated_job.page_count,
                printer_id=updated_job.printer_id,
                printer_name=updated_job.printer_name,
                result="cancelled_by_user",
            )
            return CardCallbackOutcome(
                handled=True,
                action=action,
                job=updated_job,
                card_updated=card_updated,
            )

        # --- Step 1: AWAITING_SELECTION (select printer -> enter Step 2 AWAITING_CONFIRM) ---
        if job.status == JobStatus.AWAITING_SELECTION:
            if action.startswith("print_to:"):
                target_pid = action.split(":", 1)[1].strip()
                if target_pid not in self.config.printers:
                    return CardCallbackOutcome(
                        handled=False,
                        action=action,
                        job=job,
                        reason=f"unknown_printer:{target_pid}",
                    )
                printer = self.config.printers[target_pid]
                updated_job, transitioned = (
                    self.queue.select_printer_for_confirm_if_awaiting(
                        job.id,
                        printer_id=printer.printer_id,
                        printer_name=printer.system_name,
                        default_color=printer.default_color,
                        default_duplex=printer.default_duplex,
                        now=current_dt,
                    )
                )
                if not transitioned or updated_job is None:
                    return CardCallbackOutcome(
                        handled=False,
                        action=action,
                        job=updated_job or job,
                        duplicate_or_terminal=True,
                        reason="already_handled",
                    )
                card_updated = self._update_card_confirm(updated_job, printer)
                self.audit.record(
                    msg_id=updated_job.msg_id,
                    sender_staff_id=updated_job.sender_staff_id,
                    file_name=updated_job.file_name,
                    page_count=updated_job.page_count,
                    printer_id=printer.printer_id,
                    printer_name=printer.system_name,
                    result="selected_printer_awaiting_confirm",
                    detail=(
                        f"default_color={printer.default_color},"
                        f"default_duplex={printer.default_duplex}"
                    ),
                )
                return CardCallbackOutcome(
                    handled=True,
                    action=action,
                    job=updated_job,
                    card_updated=card_updated,
                )

            logger.warning(
                "忽略错阶段卡片回调 job_id=%s status=%s action=%s",
                job.id,
                job.status.value,
                action,
            )
            return CardCallbackOutcome(
                handled=False,
                action=action,
                job=job,
                reason=f"invalid_action_in_awaiting_selection:{action}",
            )

        # --- Step 2: AWAITING_CONFIRM (toggle options, back_to_printers, confirm_print) ---
        if action in ("set_color:bw", "set_color:color"):
            new_color = action.split(":", 1)[1]
            printer = self.config.get_printer(job.printer_id)
            if new_color == "color" and not printer.supports_color:
                logger.warning(
                    "忽略单色打印机的彩色切换回调 job_id=%s printer_id=%s action=%s",
                    job.id,
                    printer.printer_id,
                    action,
                )
                return CardCallbackOutcome(
                    handled=False,
                    action=action,
                    job=job,
                    reason="color_not_supported",
                )
            updated_job, updated = self.queue.update_options_if_awaiting(
                job.id, color_mode=new_color, now=current_dt
            )
            if not updated or updated_job is None:
                return CardCallbackOutcome(
                    handled=False,
                    action=action,
                    job=updated_job or job,
                    duplicate_or_terminal=True,
                    reason="already_handled",
                )
            printer = self.config.get_printer(updated_job.printer_id)
            card_updated = self._update_card_confirm(updated_job, printer)
            return CardCallbackOutcome(
                handled=True,
                action=action,
                job=updated_job,
                card_updated=card_updated,
            )

        if action in ("set_duplex:simplex", "set_duplex:duplex"):
            new_duplex = action.split(":", 1)[1]
            updated_job, updated = self.queue.update_options_if_awaiting(
                job.id, duplex=new_duplex, now=current_dt
            )
            if not updated or updated_job is None:
                return CardCallbackOutcome(
                    handled=False,
                    action=action,
                    job=updated_job or job,
                    duplicate_or_terminal=True,
                    reason="already_handled",
                )
            printer = self.config.get_printer(updated_job.printer_id)
            card_updated = self._update_card_confirm(updated_job, printer)
            return CardCallbackOutcome(
                handled=True,
                action=action,
                job=updated_job,
                card_updated=card_updated,
            )

        if action == "back_to_printers":
            updated_job, transitioned = (
                self.queue.back_to_selection_if_awaiting_confirm(
                    job.id, now=current_dt
                )
            )
            if not transitioned or updated_job is None:
                return CardCallbackOutcome(
                    handled=False,
                    action=action,
                    job=updated_job or job,
                    duplicate_or_terminal=True,
                    reason="already_handled",
                )
            card_updated = self._update_card_selection(updated_job)
            self.audit.record(
                msg_id=updated_job.msg_id,
                sender_staff_id=updated_job.sender_staff_id,
                file_name=updated_job.file_name,
                page_count=updated_job.page_count,
                printer_id="",
                printer_name="",
                result="back_to_printers",
            )
            return CardCallbackOutcome(
                handled=True,
                action=action,
                job=updated_job,
                card_updated=card_updated,
            )

        if action == "confirm_print":
            if job.printer_id not in self.config.printers:
                return CardCallbackOutcome(
                    handled=False,
                    action=action,
                    job=job,
                    reason=f"unknown_printer:{job.printer_id}",
                )
            printer = self.config.printers[job.printer_id]
            effective_color, color_fallback, duplex_phase = (
                self._resolve_options_for_printer(job, printer)
            )
            updated_job, transitioned, ahead = (
                self.queue.confirm_and_enqueue_if_awaiting_confirm(
                    job.id,
                    effective_color=effective_color,
                    color_fallback=color_fallback,
                    duplex_phase=duplex_phase,
                    now=current_dt,
                )
            )
            if not transitioned or updated_job is None:
                return CardCallbackOutcome(
                    handled=False,
                    action=action,
                    job=updated_job or job,
                    duplicate_or_terminal=True,
                    reason="already_handled",
                )

            opt_desc, fallback_suffix = self._format_option_summary(updated_job, printer)
            if updated_job.duplex_phase == "odd_queued":
                terminal_text = (
                    f"已提交奇数页到{printer.format_queue_target()}打印队列，前面还有 {ahead} 个任务"
                    f"（{opt_desc}）{fallback_suffix}"
                )
            else:
                terminal_text = (
                    f"已提交到{printer.format_queue_target()}打印队列，前面还有 {ahead} 个任务"
                    f"（{opt_desc}）{fallback_suffix}"
                )
            card_updated = self._update_card_terminal(
                updated_job, status_text=terminal_text
            )
            if not card_updated:
                self._notify_job_user(
                    updated_job,
                    f"{terminal_text}（《{updated_job.file_name}》，共 {updated_job.page_count} 页）",
                )

            self.audit.record(
                msg_id=updated_job.msg_id,
                sender_staff_id=updated_job.sender_staff_id,
                file_name=updated_job.file_name,
                page_count=updated_job.page_count,
                printer_id=printer.printer_id,
                printer_name=printer.system_name,
                result="enqueued_via_card",
                detail=(
                    f"ahead={ahead},color={effective_color},"
                    f"color_fallback={color_fallback},duplex_phase={duplex_phase}"
                ),
            )

            if self.workers_running:
                self._workers.notify(printer.printer_id)

            return CardCallbackOutcome(
                handled=True,
                action=action,
                job=updated_job,
                ahead_count=ahead,
                card_updated=card_updated,
            )

        logger.warning(
            "忽略错阶段卡片回调 job_id=%s status=%s action=%s",
            job.id,
            job.status.value,
            action,
        )
        return CardCallbackOutcome(
            handled=False,
            action=action,
            job=job,
            reason=f"invalid_action_in_awaiting_confirm:{action}",
        )

    def _update_card_selection(self, job: PrintJob) -> bool:
        if self.card_messenger is None or not job.card_out_track_id:
            return False
        params = build_selection_card_params(
            job,
            self.config.printers,
            timeout_sec=self.config.selection_timeout_sec,
        )
        return self.card_messenger.update_card(
            out_track_id=job.card_out_track_id,
            card_params=params,
        )

    def _update_card_confirm(self, job: PrintJob, printer: PrinterConfig) -> bool:
        if self.card_messenger is None or not job.card_out_track_id:
            return False
        params = build_confirm_card_params(
            job,
            self.config.printers,
            printer,
        )
        return self.card_messenger.update_card(
            out_track_id=job.card_out_track_id,
            card_params=params,
        )

    def _update_card_awaiting_flip(
        self,
        job: PrintJob,
        *,
        status_text: str = DEFAULT_AWAITING_FLIP_STATUS_TEXT,
    ) -> bool:
        if self.card_messenger is None or not job.card_out_track_id:
            return False
        params = build_awaiting_flip_card_params(
            job,
            self.config.printers,
            status_text=status_text,
        )
        return self.card_messenger.update_card(
            out_track_id=job.card_out_track_id,
            card_params=params,
        )

    def _update_card_terminal(self, job: PrintJob, *, status_text: str) -> bool:
        if self.card_messenger is None or not job.card_out_track_id:
            return False
        params = build_terminal_card_params(
            job,
            self.config.printers,
            status_text=status_text,
        )
        return self.card_messenger.update_card(
            out_track_id=job.card_out_track_id,
            card_params=params,
        )

    def process_flip_timeouts(self, now: Optional[datetime] = None) -> tuple[int, int]:
        """Process manual-duplex AWAITING_FLIP 10-min reminders and 30-min expirations.

        Returns (reminded_count, expired_count).
        """
        current_dt = now or datetime.now(timezone.utc)
        if current_dt.tzinfo is None:
            current_dt = current_dt.replace(tzinfo=timezone.utc)

        reminded_count = 0
        for job in self.queue.list_flip_jobs_needing_reminder(now=current_dt):
            assert job.id is not None
            if not self.queue.mark_flip_reminded(job.id, now=current_dt):
                continue
            reminded_count += 1
            self._notify_job_user(
                job,
                f"⏰ 提醒：《{job.file_name}》奇数页已提交超过 10 分钟，如需打印偶数页请将纸翻面放回纸盒，再点卡片上的「继续打偶数页」（超时 30 分钟将自动取消）。",
                pop_cb=False,
            )
            self.audit.record(
                msg_id=job.msg_id,
                sender_staff_id=job.sender_staff_id,
                file_name=job.file_name,
                page_count=job.page_count,
                printer_id=job.printer_id,
                printer_name=job.printer_name,
                result="manual_duplex_flip_reminded",
            )

        expired_count = 0
        for job in self.queue.list_expired_flips(now=current_dt):
            assert job.id is not None
            expired_job, transitioned = self.queue.expire_if_awaiting_flip(
                job.id,
                delete_after_seconds=0,
                now=current_dt,
            )
            if not transitioned or expired_job is None:
                continue
            expired_count += 1
            self._update_card_terminal(
                expired_job, status_text="手动双面超时，偶数页未打印"
            )
            self._notify_job_user(
                expired_job,
                f"⏰《{expired_job.file_name}》手动双面已超时（30 分钟未继续），偶数页未打印，任务已自动取消。",
                pop_cb=True,
            )
            self.audit.record(
                msg_id=expired_job.msg_id,
                sender_staff_id=expired_job.sender_staff_id,
                file_name=expired_job.file_name,
                page_count=expired_job.page_count,
                printer_id=expired_job.printer_id,
                printer_name=expired_job.printer_name,
                result="manual_duplex_expired",
            )

        if expired_count > 0:
            self.queue.cleanup_expired_files(now=current_dt)
        return reminded_count, expired_count

    def expire_timed_out_selections(self, now: Optional[datetime] = None) -> int:
        """Expire all awaiting_selection jobs past selection_expires_at and clean their files."""
        current_dt = now or datetime.now(timezone.utc)
        if current_dt.tzinfo is None:
            current_dt = current_dt.replace(tzinfo=timezone.utc)

        candidates = self.queue.list_expired_selections(now=current_dt)
        expired_count = 0
        for candidate in candidates:
            assert candidate.id is not None
            expired_job, transitioned = self.queue.expire_if_awaiting(
                candidate.id,
                delete_after_seconds=0,
                now=current_dt,
            )
            if not transitioned or expired_job is None:
                continue
            expired_count += 1
            card_updated = self._update_card_terminal(
                expired_job, status_text="已超时取消"
            )
            if not card_updated:
                self._notify_job_user(
                    expired_job,
                    f"⏰《{expired_job.file_name}》选机已超时，已自动取消。",
                    pop_cb=True,
                )
            else:
                self._pop_reply_cb(candidate.id)
            self.audit.record(
                msg_id=expired_job.msg_id,
                sender_staff_id=expired_job.sender_staff_id,
                file_name=expired_job.file_name,
                page_count=expired_job.page_count,
                printer_id=expired_job.printer_id,
                printer_name=expired_job.printer_name,
                result="selection_expired",
            )

        if expired_count > 0:
            self.queue.cleanup_expired_files(now=current_dt)
        return expired_count

    def _execute_claimed_job(
        self,
        job: PrintJob,
        *,
        replies: Optional[list[str]] = None,
        reply_cb: Optional[ReplyCallback] = None,
        emit_submitted_reply: bool = True,
        use_legacy_defaults: bool = False,
    ) -> HandleOutcome:
        """Execute a job already in PRINTING state on its target printer backend."""
        assert job.id is not None
        out_replies = replies if replies is not None else []
        printer = self.config.get_printer(job.printer_id)

        if not job.converted_path:
            reason = "任务缺少可打印的 PDF 路径"
            job = self.queue.mark_failed(
                job.id,
                error_message=reason,
                delete_after_seconds=self.config.retention.failed_delete_seconds,
            )
            self._notify_job_user(
                job,
                f"❌ 提交打印失败（《{job.file_name}》）：{reason}。原件已按策略保留 24 小时。",
                replies=out_replies,
                reply_cb=reply_cb,
                pop_cb=True,
            )
            return HandleOutcome(
                accepted=False, job=job, replies=out_replies, rejection_reason=reason
            )

        print_options = self._build_print_options_for_job(
            job, printer, use_legacy_defaults=use_legacy_defaults
        )

        try:
            print_result = self.backend.print_pdf(
                Path(job.converted_path),
                printer,
                print_options,
            )
        except PrintBackendError as exc:
            self._pop_suppress_worker_submitted(job.id)
            reason = str(exc)
            job = self.queue.mark_failed(
                job.id,
                error_message=reason,
                delete_after_seconds=self.config.retention.failed_delete_seconds,
            )
            self._notify_job_user(
                job,
                f"❌ 提交到{printer.format_queue_target()}打印队列失败（《{job.file_name}》）：{reason}。"
                "原件已按策略保留 24 小时以便排查。",
                replies=out_replies,
                reply_cb=reply_cb,
                pop_cb=True,
            )
            self.audit.record(
                msg_id=job.msg_id,
                sender_staff_id=job.sender_staff_id,
                file_name=job.file_name,
                page_count=job.page_count,
                printer_id=printer.printer_id,
                printer_name=printer.system_name,
                result="failed_print",
                detail=reason,
            )
            return HandleOutcome(
                accepted=True,
                job=job,
                replies=out_replies,
                rejection_reason=reason,
            )

        # Manual duplex Phase 1 (odd pages submitted) -> AWAITING_FLIP, release FIFO worker immediately
        if job.duplex_phase == "odd_queued":
            job = self.queue.mark_awaiting_flip(
                job.id,
                remind_after_seconds=self.config.flip_remind_sec,
                expires_in_seconds=self.config.flip_timeout_sec,
            )
            self._update_card_awaiting_flip(job)
            opt_desc, fallback_suffix = self._format_option_summary(job, printer)
            flip_notice = (
                f"《{job.file_name}》奇数页已提交到{printer.format_queue_target()}打印队列"
                f"（共 {job.page_count} 页，{opt_desc}）{fallback_suffix}，"
                "请将纸翻面放回纸盒，再点卡片上的「继续打偶数页」（30 分钟内有效）"
            )
            self._notify_job_user(
                job,
                flip_notice,
                replies=out_replies,
                reply_cb=reply_cb,
                pop_cb=False,
            )
            self.audit.record(
                msg_id=job.msg_id,
                sender_staff_id=job.sender_staff_id,
                file_name=job.file_name,
                page_count=job.page_count,
                printer_id=printer.printer_id,
                printer_name=printer.system_name,
                result="manual_duplex_odd_submitted",
            )
            return HandleOutcome(
                accepted=True,
                job=job,
                print_result=print_result,
                replies=out_replies,
            )

        # Manual duplex Phase 2 (even pages submitted) -> DONE
        if job.duplex_phase == "even_queued":
            job = self.queue.mark_done(
                job.id,
                backend_record_path=print_result.record_path,
                delete_after_seconds=self.config.retention.success_delete_seconds,
                duplex_phase="even_done",
            )
            self._update_card_terminal(job, status_text="已完成（手动双面）")
            self._notify_job_user(
                job,
                f"偶数页已提交到{printer.format_queue_target()}打印队列（《{job.file_name}》，手动双面完成，出纸请确认）",
                replies=out_replies,
                reply_cb=reply_cb,
                pop_cb=True,
            )
            self.audit.record(
                msg_id=job.msg_id,
                sender_staff_id=job.sender_staff_id,
                file_name=job.file_name,
                page_count=job.page_count,
                printer_id=printer.printer_id,
                printer_name=printer.system_name,
                result="submitted_to_queue",
                detail="manual_duplex_even",
            )
            return HandleOutcome(
                accepted=True,
                job=job,
                print_result=print_result,
                replies=out_replies,
            )

        # Normal / auto-duplex / single-page skip completion
        job = self.queue.mark_done(
            job.id,
            backend_record_path=print_result.record_path,
            delete_after_seconds=self.config.retention.success_delete_seconds,
        )

        # Strict wording discipline: NEVER say "打印成功"
        already_notified = self._pop_suppress_worker_submitted(job.id)
        if emit_submitted_reply and not already_notified:
            if use_legacy_defaults:
                msg_text = (
                    f"已提交到{printer.format_queue_target()}打印队列"
                    f"（《{job.file_name}》，共 {job.page_count} 页）"
                )
            else:
                opt_desc, fallback_suffix = self._format_option_summary(job, printer)
                msg_text = (
                    f"已提交到{printer.format_queue_target()}打印队列"
                    f"（《{job.file_name}》，共 {job.page_count} 页，{opt_desc}）{fallback_suffix}"
                )
            self._notify_job_user(
                job,
                msg_text,
                replies=out_replies,
                reply_cb=reply_cb,
                pop_cb=True,
            )
        else:
            self._pop_reply_cb(job.id)

        self.audit.record(
            msg_id=job.msg_id,
            sender_staff_id=job.sender_staff_id,
            file_name=job.file_name,
            page_count=job.page_count,
            printer_id=printer.printer_id,
            printer_name=printer.system_name,
            result="submitted_to_queue",
        )

        return HandleOutcome(
            accepted=True,
            job=job,
            print_result=print_result,
            replies=out_replies,
        )

    def _execute_sync_direct(
        self,
        job: PrintJob,
        *,
        replies: list[str],
        reply_cb: Optional[ReplyCallback] = None,
    ) -> HandleOutcome:
        """v1 synchronous two-stage receipt + immediate print submission."""
        assert job.id is not None

        # Stage-1 receipt: immediately inform user file received and page count
        stage1_msg = f"已收到《{job.file_name}》，共 {job.page_count} 页，打印中"
        self._emit_reply(stage1_msg, replies, reply_cb)

        if job.status == JobStatus.CONVERTED:
            job = self.queue.mark_queued(job.id)
        job = self.queue.mark_printing(job.id)
        return self._execute_claimed_job(
            job,
            replies=replies,
            reply_cb=reply_cb,
            emit_submitted_reply=True,
            use_legacy_defaults=True,
        )

    def recover_unfinished_jobs(
        self,
        *,
        now: Optional[datetime] = None,
        reply_cb: Optional[ReplyCallback] = None,
        resume_queued_sync: Optional[bool] = None,
    ) -> list[HandleOutcome]:
        """Inspect SQLite queue after service restart and recover unfinished jobs per v2 rules:

        - PRINTING: interrupted mid-print -> mark FAILED ("服务重启中断") and NEVER auto-reprint.
        - AWAITING_SELECTION: expired -> mark EXPIRED + delete files; unexpired -> keep waiting.
        - QUEUED: re-enqueue into original printer worker (or run sync if workers are not started).
        - RECEIVED/DOWNLOADED/CONVERTED: resume pipeline.
        """
        current_dt = now or datetime.now(timezone.utc)
        if current_dt.tzinfo is None:
            current_dt = current_dt.replace(tzinfo=timezone.utc)

        unfinished = self.queue.list_unfinished_jobs()
        outcomes: list[HandleOutcome] = []
        printers_to_wake: set[str] = set()

        for job in unfinished:
            assert job.id is not None
            logger.info(
                "启动恢复未完成任务 #%s msg_id=%s status=%s file=%s",
                job.id,
                job.msg_id,
                job.status.value,
                job.file_name,
            )

            # 1. PRINTING interrupted by restart -> FAILED, DO NOT auto-reprint!
            if job.status == JobStatus.PRINTING:
                reason = "服务重启中断，未自动重打（防止重复出纸）"
                failed_job = self.queue.mark_failed(
                    job.id,
                    error_message=reason,
                    delete_after_seconds=self.config.retention.failed_delete_seconds,
                )
                self.audit.record(
                    msg_id=failed_job.msg_id,
                    sender_staff_id=failed_job.sender_staff_id,
                    file_name=failed_job.file_name,
                    page_count=failed_job.page_count,
                    printer_id=failed_job.printer_id,
                    printer_name=failed_job.printer_name,
                    result="failed_restart_interrupted",
                    detail=reason,
                )
                outcomes.append(
                    HandleOutcome(
                        accepted=False,
                        job=failed_job,
                        rejection_reason=reason,
                    )
                )
                continue

            # 2. AWAITING_SELECTION / AWAITING_CONFIRM -> expire if past deadline, else keep waiting
            if job.status in (JobStatus.AWAITING_SELECTION, JobStatus.AWAITING_CONFIRM):
                if (
                    job.selection_expires_at
                    and job.selection_expires_at <= current_dt.isoformat()
                ):
                    expired_job, transitioned = self.queue.expire_if_awaiting(
                        job.id,
                        delete_after_seconds=0,
                        now=current_dt,
                    )
                    if transitioned and expired_job is not None:
                        self.queue.cleanup_expired_files(now=current_dt)
                        card_updated = self._update_card_terminal(
                            expired_job, status_text="已超时取消"
                        )
                        if not card_updated:
                            self._notify_job_user(
                                expired_job,
                                f"⏰《{expired_job.file_name}》选机已超时，已自动取消。",
                                reply_cb=reply_cb,
                            )
                        self.audit.record(
                            msg_id=expired_job.msg_id,
                            sender_staff_id=expired_job.sender_staff_id,
                            file_name=expired_job.file_name,
                            page_count=expired_job.page_count,
                            printer_id=expired_job.printer_id,
                            printer_name=expired_job.printer_name,
                            result="selection_expired_on_restart",
                        )
                        outcomes.append(
                            HandleOutcome(
                                accepted=False,
                                job=expired_job,
                                rejection_reason="选机超时，已自动取消",
                            )
                        )
                continue

            # 2b. AWAITING_FLIP -> expire if past 30-min deadline, else keep waiting
            if job.status == JobStatus.AWAITING_FLIP:
                if (
                    job.flip_expires_at
                    and job.flip_expires_at <= current_dt.isoformat()
                ):
                    expired_job, transitioned = self.queue.expire_if_awaiting_flip(
                        job.id,
                        delete_after_seconds=0,
                        now=current_dt,
                    )
                    if transitioned and expired_job is not None:
                        self.queue.cleanup_expired_files(now=current_dt)
                        self._update_card_terminal(
                            expired_job, status_text="手动双面超时，偶数页未打印"
                        )
                        self._notify_job_user(
                            expired_job,
                            f"⏰《{expired_job.file_name}》手动双面已超时（30 分钟未继续），偶数页未打印，任务已自动取消。",
                            reply_cb=reply_cb,
                        )
                        self.audit.record(
                            msg_id=expired_job.msg_id,
                            sender_staff_id=expired_job.sender_staff_id,
                            file_name=expired_job.file_name,
                            page_count=expired_job.page_count,
                            printer_id=expired_job.printer_id,
                            printer_name=expired_job.printer_name,
                            result="manual_duplex_expired_on_restart",
                        )
                        outcomes.append(
                            HandleOutcome(
                                accepted=False,
                                job=expired_job,
                                rejection_reason="手动双面超时，偶数页未打印",
                            )
                        )
                continue

            # 3. QUEUED -> wake original printer worker (or execute sync if requested)
            if job.status == JobStatus.QUEUED:
                should_run_sync = (
                    resume_queued_sync
                    if resume_queued_sync is not None
                    else (not self.workers_running)
                )
                if should_run_sync:
                    claimed = self.queue.mark_printing(job.id)
                    outcome = self._execute_claimed_job(
                        claimed,
                        reply_cb=reply_cb,
                        emit_submitted_reply=True,
                    )
                    outcomes.append(outcome)
                else:
                    printers_to_wake.add(job.printer_id)
                    outcomes.append(HandleOutcome(accepted=True, job=job))
                continue

            # 4. RECEIVED -> attempt re-download or fail cleanly
            replies: list[str] = []
            if job.status == JobStatus.RECEIVED:
                recovered_msg = IncomingFileMessage(
                    msg_id=job.msg_id,
                    sender_staff_id=job.sender_staff_id,
                    sender_nick="",
                    conversation_type="1",
                    msg_type="file",
                    file_name=job.file_name,
                    download_code=job.download_code,
                    printer_id=job.printer_id,
                )
                try:
                    downloaded = self.downloader.download(
                        recovered_msg,
                        job_id=job.id,
                        dest_dir=self.config.downloads_dir,
                        max_bytes=self.config.limits.max_file_size_bytes,
                    )
                    job = self.queue.mark_downloaded(
                        job.id,
                        source_path=downloaded.local_path,
                        file_size=downloaded.file_size,
                        file_name=downloaded.file_name,
                        file_ext=downloaded.local_path.suffix.lower() or job.file_ext,
                    )
                except DownloadError as exc:
                    reason = f"服务重启恢复下载失败（临时链接可能已过期，请重发文件）: {exc}"
                    job = self.queue.mark_failed(
                        job.id,
                        error_message=reason,
                        delete_after_seconds=self.config.retention.failed_delete_seconds,
                    )
                    self.audit.record(
                        msg_id=job.msg_id,
                        sender_staff_id=job.sender_staff_id,
                        file_name=job.file_name,
                        page_count=0,
                        printer_id=job.printer_id,
                        printer_name=job.printer_name,
                        result="failed_recovery_download",
                        detail=reason,
                    )
                    outcomes.append(
                        HandleOutcome(
                            accepted=False,
                            job=job,
                            replies=replies,
                            rejection_reason=reason,
                        )
                    )
                    continue

            # 5. DOWNLOADED / CONVERTED -> resume pipeline
            outcome = self._process_downloaded_job(
                job,
                replies=replies,
                reply_cb=reply_cb,
            )
            outcomes.append(outcome)

        for pid in printers_to_wake:
            self._workers.notify(pid)

        return outcomes

    def run_cleanup(self, now: Optional[datetime] = None) -> int:
        """Delete expired local files according to retention policy."""
        return self.queue.cleanup_expired_files(now=now)

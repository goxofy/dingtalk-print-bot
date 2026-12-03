"""Production entrypoint for running the DingTalk Print Bot in Stream mode (v2)."""

from __future__ import annotations

import argparse
import logging
import threading
import time
from typing import Optional

from app.bot import DingTalkUserNotifier, build_stream_client
from app.cards import DingTalkCardMessenger
from app.config import load_config
from app.downloader import DingTalkFileDownloader
from app.service import PrintBotService

logger = logging.getLogger("dingtalk_print_bot.main")


def _start_maintenance_worker(
    service: PrintBotService,
    cleanup_interval_seconds: int,
    stop_event: threading.Event,
) -> threading.Thread:
    """Background loop handling selection timeouts, manual-duplex flip reminders/timeouts, and file cleanup."""
    tick_seconds = min(max(cleanup_interval_seconds, 5), 10)

    def _loop() -> None:
        last_cleanup = time.monotonic()
        while not stop_event.wait(tick_seconds):
            try:
                expired = service.expire_timed_out_selections()
                if expired > 0:
                    logger.info("选机超时扫描：已自动取消 %d 个超时未选机任务", expired)
            except Exception as exc:
                logger.error("选机超时扫描异常: %s", exc)

            try:
                reminded, flip_expired = service.process_flip_timeouts()
                if reminded > 0 or flip_expired > 0:
                    logger.info(
                        "手动双面翻纸巡检：提醒 %d 个任务，超时取消 %d 个任务",
                        reminded,
                        flip_expired,
                    )
            except Exception as exc:
                logger.error("手动双面翻纸巡检异常: %s", exc)

            now = time.monotonic()
            if now - last_cleanup >= max(cleanup_interval_seconds, 5):
                last_cleanup = now
                try:
                    cleaned = service.run_cleanup()
                    if cleaned > 0:
                        logger.info("定时清理完成：已清理 %d 个过期任务的本地文件", cleaned)
                except Exception as exc:
                    logger.error("定时清理异常: %s", exc)

    thread = threading.Thread(target=_loop, name="maintenance-worker", daemon=True)
    thread.start()
    return thread


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="启动钉钉打印机器人（Stream 模式）")
    parser.add_argument("--config", default=None, help="YAML 配置文件路径（默认 config.yaml）")
    parser.add_argument("--env-file", default=None, help=".env 凭证文件路径（默认 .env）")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    config = load_config(config_path=args.config, env_file=args.env_file)
    config.ensure_directories()

    downloader = DingTalkFileDownloader(config.credentials)
    card_messenger = DingTalkCardMessenger(downloader.get_access_token)
    user_notifier = DingTalkUserNotifier(
        downloader.get_access_token,
        robot_code=config.credentials.robot_code,
    )
    service = PrintBotService(
        config,
        downloader=downloader,
        card_messenger=card_messenger,
        user_notifier=user_notifier,
    )

    # 1. Clean up any already-expired files from previous runs
    cleaned = service.run_cleanup()
    if cleaned:
        logger.info("启动清理：已删除 %d 个过期任务的本地文件", cleaned)

    # 2. Recover unfinished jobs per v2 rules BEFORE starting workers:
    #    - PRINTING -> FAILED (never auto-reprint)
    #    - expired AWAITING_SELECTION -> EXPIRED + cleanup
    #    - QUEUED -> left queued so per-printer FIFO workers pick them up below
    recovered = service.recover_unfinished_jobs(resume_queued_sync=False)
    if recovered:
        logger.info("启动恢复：已扫描处理 %d 个未完成历史任务", len(recovered))

    # 3. Start per-printer FIFO worker threads (will immediately drain recovered QUEUED jobs)
    service.start_workers()

    # 4. Start background maintenance thread (selection timeouts + file retention cleanup)
    stop_event = threading.Event()
    _start_maintenance_worker(
        service,
        cleanup_interval_seconds=config.retention.cleanup_interval_seconds,
        stop_event=stop_event,
    )

    # 5. Connect to DingTalk Stream (chatbot messages + interactive card callbacks)
    client = build_stream_client(config, service)
    printer_summary = ", ".join(
        f"{p.printer_id}={p.display_name}({p.system_name},color={'Y' if p.supports_color else 'N'},duplex={p.duplex},default={p.default_color}/{p.default_duplex})"
        for p in config.printers.values()
    )
    logger.info(
        "钉钉打印机器人 v3.5 启动成功（backend=%s, printers=[%s], card_enabled=%s, card_template=%s）",
        config.backend,
        printer_summary,
        config.card.enabled,
        "已配置" if config.card.has_template else "未配置（将降级默认机）",
    )
    try:
        client.start_forever()
    except KeyboardInterrupt:
        logger.info("收到退出信号，正在停止...")
    finally:
        stop_event.set()
        service.stop_workers(timeout=5.0)
        time.sleep(0.1)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

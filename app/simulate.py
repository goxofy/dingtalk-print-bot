"""Local simulation CLI for end-to-end verification without DingTalk credentials.

Usage:
    python -m app.simulate <local_file_path> [options]
    python -m app.simulate <local_file_path> --interactive --select 2 --sender staff_a
    python -m app.simulate --list-jobs
    python -m app.simulate --recover
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import uuid
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from app.cards import MockCardMessenger
from app.config import CardConfig, load_config
from app.downloader import LocalFileDownloader
from app.models import CardCallbackEvent, IncomingFileMessage
from app.print_backends import MockPrinterBackend, create_printer_backend
from app.service import PrintBotService


def _print_reply_to_console(text: str) -> None:
    print(f"[机器人回执] {text}")


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="钉钉打印机器人本地模拟入口（无需真实钉钉凭证与物理打印机）"
    )
    parser.add_argument(
        "file_path",
        nargs="?",
        help="要模拟发送给机器人的本地文件路径（PDF / JPG / PNG / Office 等）",
    )
    parser.add_argument(
        "--config",
        default="config.yaml",
        help="配置文件路径（默认 config.yaml）",
    )
    parser.add_argument(
        "--sender",
        default=None,
        help="模拟发送人的 staffId（默认取配置白名单第一个成员）",
    )
    parser.add_argument(
        "--msg-id",
        default=None,
        help="指定模拟消息 msgId（用于测试重复投递去重；默认自动生成）",
    )
    parser.add_argument(
        "--printer",
        default=None,
        help="指定目标打印机编号（非互动模式下直打指定机）",
    )
    parser.add_argument(
        "--chat-type",
        default="1",
        choices=["1", "2"],
        help="会话类型：1=单聊（默认），2=群聊（应被拒收）",
    )
    parser.add_argument(
        "--msg-type",
        default="file",
        choices=["file", "picture"],
        help="消息类型：file（默认）或 picture",
    )
    parser.add_argument(
        "--fail-print",
        default=None,
        help="注入 mock 打印后端失败原因（用于模拟打印异常和 24 小时原件保留）",
    )
    parser.add_argument(
        "--interactive",
        action="store_true",
        help="启用 v2 互动选机卡片 + 每机独立 FIFO worker 模式",
    )
    parser.add_argument(
        "--template-id",
        default=None,
        help="互动模式下覆盖卡片模板 ID（传空字符串可测试未配置模板的降级路径）",
    )
    parser.add_argument(
        "--select",
        default=None,
        help="互动模式下模拟点击的按钮：打印机编号（如 1、2）或 cancel",
    )
    parser.add_argument(
        "--clicker",
        default=None,
        help="互动模式下模拟点击卡片的用户 staffId（默认与 --sender 相同，可用于测试跨人点击拒收）",
    )
    parser.add_argument(
        "--expire",
        action="store_true",
        help="互动模式下模拟超过 selection_timeout_sec 未选机并触发超时取消",
    )
    parser.add_argument(
        "--list-jobs",
        action="store_true",
        help="列出 SQLite 队列中的历史任务",
    )
    parser.add_argument(
        "--recover",
        action="store_true",
        help="执行启动恢复流程，检查并恢复队列中的未完成任务",
    )
    parser.add_argument(
        "--cleanup",
        action="store_true",
        help="立即执行一次过期本地文件清理检查",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="输出详细日志",
    )

    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.INFO if args.verbose else logging.WARNING,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    config = load_config(config_path=args.config)
    if args.interactive:
        if args.template_id is not None:
            card_cfg = CardConfig(enabled=True, template_id=args.template_id)
        elif not config.card.has_template:
            card_cfg = CardConfig(enabled=True, template_id="sim_mock_template")
        else:
            card_cfg = config.card
        config = replace(config, card=card_cfg)

    config.ensure_directories()

    if args.fail_print:
        backend = MockPrinterBackend(
            records_dir=config.mock_prints_dir,
            fail_with=args.fail_print,
        )
    elif args.interactive and config.backend != "mock":
        # Safety guard: simulation interactive mode never hits a real physical printer
        backend = MockPrinterBackend(records_dir=config.mock_prints_dir)
    else:
        backend = create_printer_backend(config)

    card_messenger = MockCardMessenger() if args.interactive else None
    service = PrintBotService(
        config,
        downloader=LocalFileDownloader(),
        backend=backend,
        card_messenger=card_messenger,
    )

    if args.list_jobs:
        jobs = service.queue.list_jobs(limit=50)
        if not jobs:
            print("队列中暂无任务。")
            return 0
        for job in jobs:
            p_cfg = config.printers.get(job.printer_id)
            p_disp = p_cfg.display_name if p_cfg else f"{job.printer_id} 号机"
            print(
                f"#{job.id} | msg_id={job.msg_id} | sender={job.sender_staff_id} | "
                f"status={job.status.value} | file={job.file_name} | "
                f"pages={job.page_count} | printer={p_disp}({job.printer_id}) | "
                f"error={job.error_message or '-'}"
            )
        return 0

    if args.recover:
        outcomes = service.recover_unfinished_jobs(reply_cb=_print_reply_to_console)
        print(f"启动恢复完成：共处理 {len(outcomes)} 个未完成任务。")
        return 0

    if args.cleanup:
        cleaned = service.run_cleanup()
        print(f"过期文件清理完成：共清理 {cleaned} 个任务。")
        return 0

    if not args.file_path:
        parser.error("请提供本地文件路径，或使用 --list-jobs / --recover / --cleanup")

    local_path = Path(args.file_path).resolve()
    sender = args.sender
    if sender is None:
        sender = sorted(config.allowed_staff_ids)[0] if config.allowed_staff_ids else "staff_owner_001"
    msg_id = args.msg_id or f"sim_{uuid.uuid4().hex[:12]}"

    msg = IncomingFileMessage(
        msg_id=msg_id,
        sender_staff_id=sender,
        sender_nick="模拟用户",
        conversation_type=args.chat_type,
        msg_type=args.msg_type,
        file_name=local_path.name,
        download_code=f"local://{local_path}",
        printer_id=args.printer,
        raw_local_path=local_path,
    )

    print("=== 模拟收到钉钉单聊文件消息 ===")
    print(f"  msgId      : {msg.msg_id}")
    print(f"  sender     : {msg.sender_staff_id}")
    print(f"  fileName   : {msg.file_name}")
    print(f"  backend    : {backend.name}")
    print(f"  interactive: {args.interactive}")
    print("================================")

    if args.interactive:
        service.start_workers()

    try:
        outcome = service.handle_file_message(msg, reply_cb=_print_reply_to_console)

        if args.interactive and card_messenger is not None and outcome.card_out_track_id:
            sent = card_messenger.cards_by_id.get(outcome.card_out_track_id, {})
            print(f"[选机卡片已发送] outTrackId={outcome.card_out_track_id}")
            print(json.dumps(sent.get("card_params", {}), ensure_ascii=False, indent=2))

            if args.expire:
                future = datetime.now(timezone.utc) + timedelta(
                    seconds=config.selection_timeout_sec + 5
                )
                expired_cnt = service.expire_timed_out_selections(now=future)
                print(f"[模拟选机超时] expired={expired_cnt}")
            elif args.select:
                action = "cancel" if args.select == "cancel" else f"print_to:{args.select}"
                clicker = args.clicker or sender
                cb_outcome = service.handle_card_callback(
                    CardCallbackEvent(
                        clicker_staff_id=clicker,
                        out_track_id=outcome.card_out_track_id,
                        action=action,
                        job_id=outcome.job.id if outcome.job else None,
                    )
                )
                print(
                    f"[卡片回调结果] clicker={clicker} action={action} "
                    f"handled={cb_outcome.handled} reason={cb_outcome.reason or '-'}"
                )
                if cb_outcome.handled and action.startswith("print_to:"):
                    confirm_outcome = service.handle_card_callback(
                        CardCallbackEvent(
                            clicker_staff_id=clicker,
                            out_track_id=outcome.card_out_track_id,
                            action="confirm_print",
                            job_id=outcome.job.id if outcome.job else None,
                        )
                    )
                    print(
                        f"[卡片确认结果] clicker={clicker} action=confirm_print "
                        f"handled={confirm_outcome.handled} reason={confirm_outcome.reason or '-'}"
                    )
                if card_messenger.updated_cards:
                    last_update = card_messenger.updated_cards[-1]["card_params"]
                    print(f"[卡片已更新] status_text={last_update.get('status_text')}")

        if args.interactive:
            service.wait_for_idle(timeout=10.0)
    finally:
        if args.interactive:
            service.stop_workers(timeout=5.0)

    final_job = (
        service.queue.get_by_id(outcome.job.id)
        if outcome.job and outcome.job.id is not None
        else outcome.job
    )

    print("================================")
    summary = {
        "accepted": outcome.accepted,
        "duplicate": outcome.duplicate,
        "rejection_reason": outcome.rejection_reason,
        "job_id": final_job.id if final_job else None,
        "status": final_job.status.value if final_job else None,
        "page_count": final_job.page_count if final_job else 0,
        "orientation": final_job.orientation if final_job else None,
        "printer_id": final_job.printer_id if final_job else None,
        "printer_name": final_job.printer_name if final_job else None,
        "card_out_track_id": final_job.card_out_track_id if final_job else None,
        "mock_record_path": (
            final_job.backend_record_path
            if final_job and final_job.backend_record_path
            else (outcome.print_result.record_path if outcome.print_result else None)
        ),
        "cleanup_at": final_job.cleanup_at if final_job else None,
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if (outcome.accepted and (final_job is None or final_job.status.value != "failed")) else 1


if __name__ == "__main__":
    sys.exit(main())

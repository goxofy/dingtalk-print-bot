"""v3.3 unit & integration tests: terminal card text cleanup & all-stage whitespace/copy hygiene.

All tests are 100% mocked (no real DingTalk, printer, or WPS calls).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.cards import (
    MockCardMessenger,
    build_awaiting_flip_card_params,
    build_confirm_card_params,
    build_selection_card_params,
    build_terminal_card_params,
)
from app.config import (
    AppConfig,
    CardConfig,
    CupsConfig,
    DingTalkCredentials,
    LimitsConfig,
    RetentionConfig,
    SumatraConfig,
)
from app.downloader import LocalFileDownloader
from app.models import (
    CardCallbackEvent,
    IncomingFileMessage,
    JobStatus,
    PrinterConfig,
    PrintJob,
    PrintOptions,
)
from app.print_backends import MockPrinterBackend
from app.service import PrintBotService
from tests.conftest import create_pdf


def _assert_clean_text(value: str) -> None:
    assert value == value.strip(), f"Leading/trailing whitespace found: {value!r}"
    assert "\n\n" not in value, f"Blank line found: {value!r}"
    for line in value.splitlines():
        assert line.strip(), f"Empty line found in: {value!r}"
        assert line == line.rstrip(), f"Trailing spaces on line: {line!r}"


def _make_v33_config(tmp_path: Path, *, template_id: str = "tpl_v33") -> AppConfig:
    cfg = AppConfig(
        backend="mock",
        work_dir=tmp_path / "work",
        printers={
            "1": PrinterConfig(
                printer_id="1",
                system_name="Printer_Office",
                display_name="办公室打印机",
                supports_color=True,
                duplex="auto",
                default_color="bw",
                default_duplex="duplex",
            ),
            "2": PrinterConfig(
                printer_id="2",
                system_name="Printer_SiteA",
                display_name="中登打印机",
                driver="brlaser",
                supports_color=False,
                duplex="manual",
                default_color="bw",
                default_duplex="simplex",
            ),
            "3": PrinterConfig(
                printer_id="3",
                system_name="Printer_SiteB",
                display_name="碧桂园打印机",
                supports_color=False,
                duplex="manual",
                default_color="bw",
                default_duplex="simplex",
            ),
        },
        default_printer="2",
        print_defaults=PrintOptions(),
        limits=LimitsConfig(),
        retention=RetentionConfig(),
        allowed_staff_ids=frozenset({"staff_alice"}),
        sumatra=SumatraConfig(),
        cups=CupsConfig(),
        card=CardConfig(enabled=True, template_id=template_id),
        selection_timeout_sec=300,
        flip_remind_sec=600,
        flip_timeout_sec=1800,
        credentials=DingTalkCredentials("cid", "csec", "rcode"),
    )
    cfg.ensure_directories()
    return cfg


def _make_msg(local_path: Path, *, msg_id: str) -> IncomingFileMessage:
    return IncomingFileMessage(
        msg_id=msg_id,
        sender_staff_id="staff_alice",
        sender_nick="Alice",
        conversation_type="1",
        msg_type="file",
        file_name=local_path.name,
        download_code=f"local://{local_path}",
        raw_local_path=local_path,
    )


def test_all_card_builders_clean_whitespace_and_options_text_by_stage() -> None:
    """Direct builder checks across Step 1, Step 2, AWAITING_FLIP, and Terminal with noisy inputs."""
    printers = {
        "1": PrinterConfig("1", "Printer_Office", "办公室打印机", supports_color=True, duplex="auto", default_color="bw", default_duplex="duplex"),
        "2": PrinterConfig("2", "Printer_SiteA", "中登打印机", supports_color=False, duplex="manual", default_color="bw", default_duplex="simplex"),
    }
    noisy_job = PrintJob(
        id=9,
        msg_id="m_clean",
        sender_staff_id="staff_alice",
        file_name="  合同.pdf \n\n ",
        file_ext=".pdf",
        file_size=2048,
        page_count=4,
        orientation="portrait",
        printer_id="1",
        printer_name="Printer_Office",
        status=JobStatus.AWAITING_CONFIRM,
        color_mode="bw",
        duplex="duplex",
    )

    # Step 1: 2-line status_text (preserving internal \n), options_text key present and empty
    s1 = build_selection_card_params(noisy_job, printers, timeout_sec=300)
    assert s1["status_text"].splitlines() == [
        "请选择打印目标（5 分钟内有效）",
        "先选择打印机，下一步确认打印选项",
    ]
    assert "options_text" in s1 and s1["options_text"] == ""
    _assert_clean_text(s1["body"])
    _assert_clean_text(s1["content"])
    _assert_clean_text(s1["status_text"])
    assert s1["body"] == s1["content"]

    # Step 2: 2-line status_text (printer + current options), options_text key present and empty
    s2 = build_confirm_card_params(noisy_job, printers, printers["1"])
    assert s2["status_text"].splitlines() == [
        "已选：办公室打印机",
        "当前选择：黑白 · 双面",
    ]
    assert "options_text" in s2 and s2["options_text"] == ""
    _assert_clean_text(s2["body"])
    _assert_clean_text(s2["status_text"])

    # AWAITING_FLIP: single concise guidance line in status_text, no duplicate / stale text
    s_flip_default = build_awaiting_flip_card_params(noisy_job, printers)
    assert len(s_flip_default["status_text"].splitlines()) == 1
    assert "当前选择" not in s_flip_default["status_text"]
    assert "翻面" in s_flip_default["status_text"] and "继续打偶数页" in s_flip_default["status_text"]
    assert "options_text" in s_flip_default and s_flip_default["options_text"] == ""
    _assert_clean_text(s_flip_default["body"])
    _assert_clean_text(s_flip_default["status_text"])

    s_flip_noisy = build_awaiting_flip_card_params(
        noisy_job, printers, status_text="  奇数页已提交，请翻纸后点继续 \n\n"
    )
    assert s_flip_noisy["status_text"] == "奇数页已提交，请翻纸后点继续"
    assert "options_text" in s_flip_noisy and s_flip_noisy["options_text"] == ""

    # Terminal: single-line status_text, options_text == "" and body/status_text strictly clean
    for raw_status in (
        "  已取消打印\n\n",
        "已取消打印（偶数页未打印） ",
        "\n已超时取消\n",
        "手动双面超时，偶数页未打印\n",
        "已完成（手动双面）  ",
        "已提交到『办公室打印机』打印队列，前面还有 0 个任务（黑白 · 自动双面）\n",
    ):
        s_term = build_terminal_card_params(noisy_job, printers, status_text=raw_status)
        assert s_term["show_buttons"] == "false"
        assert "options_text" in s_term and s_term["options_text"] == ""
        assert len(s_term["status_text"].splitlines()) == 1
        _assert_clean_text(s_term["body"])
        _assert_clean_text(s_term["content"])
        _assert_clean_text(s_term["status_text"])
        assert s_term["body"] == s_term["content"]


def test_end_to_end_terminal_cards_and_receipts_have_no_stale_options_or_blank_lines(
    tmp_path: Path,
) -> None:
    """E2E service flows verify every terminal state clears options_text and receipts have no trailing blanks."""
    cfg = _make_v33_config(tmp_path)
    cards = MockCardMessenger()
    service = PrintBotService(
        cfg,
        downloader=LocalFileDownloader(),
        backend=MockPrinterBackend(cfg.mock_prints_dir),
        card_messenger=cards,
    )
    service.start_workers()
    try:
        all_replies: list[str] = []

        # 1) Cancel in Step 1 -> options_text == ""
        pdf1 = create_pdf(tmp_path / "can1.pdf", pages=2)
        o1 = service.handle_file_message(_make_msg(pdf1, msg_id="v33_can1"), reply_cb=all_replies.append)
        service.handle_card_callback(CardCallbackEvent("staff_alice", o1.card_out_track_id or "", "cancel"))
        c1 = cards.cards_by_id[o1.card_out_track_id]["card_params"]
        assert c1["status_text"] == "已取消打印"
        assert c1["options_text"] == ""
        _assert_clean_text(c1["body"])

        # 2) Cancel in Step 2 -> 2-line status_text before cancel, 1-line & options_text == "" after
        pdf2 = create_pdf(tmp_path / "can2.pdf", pages=2)
        o2 = service.handle_file_message(_make_msg(pdf2, msg_id="v33_can2"), reply_cb=all_replies.append)
        service.handle_card_callback(CardCallbackEvent("staff_alice", o2.card_out_track_id or "", "print_to:2"))
        assert cards.cards_by_id[o2.card_out_track_id]["card_params"]["status_text"] == "已选：中登打印机\n当前选择：黑白 · 单面"
        assert cards.cards_by_id[o2.card_out_track_id]["card_params"]["options_text"] == ""
        service.handle_card_callback(CardCallbackEvent("staff_alice", o2.card_out_track_id or "", "cancel"))
        c2 = cards.cards_by_id[o2.card_out_track_id]["card_params"]
        assert c2["status_text"] == "已取消打印"
        assert c2["options_text"] == ""
        _assert_clean_text(c2["body"])

        # 3) Timeout expiry -> options_text == ""
        pdf3 = create_pdf(tmp_path / "exp1.pdf", pages=2)
        o3 = service.handle_file_message(_make_msg(pdf3, msg_id="v33_exp1"), reply_cb=all_replies.append)
        service.expire_timed_out_selections(now=datetime.now(timezone.utc) + timedelta(seconds=310))
        c3 = cards.cards_by_id[o3.card_out_track_id]["card_params"]
        assert c3["status_text"] == "已超时取消"
        assert c3["options_text"] == ""
        _assert_clean_text(c3["body"])

        # 4) Auto-duplex submit -> options_text == ""
        pdf4 = create_pdf(tmp_path / "hp_done.pdf", pages=3)
        o4 = service.handle_file_message(_make_msg(pdf4, msg_id="v33_hp"), reply_cb=all_replies.append)
        service.handle_card_callback(CardCallbackEvent("staff_alice", o4.card_out_track_id or "", "print_to:1"))
        service.handle_card_callback(CardCallbackEvent("staff_alice", o4.card_out_track_id or "", "confirm_print"))
        assert service.wait_for_idle(timeout=5.0)
        c4 = cards.cards_by_id[o4.card_out_track_id]["card_params"]
        assert "办公室打印机" in c4["status_text"]
        assert c4["options_text"] == ""
        _assert_clean_text(c4["body"])
        _assert_clean_text(c4["status_text"])

        # 5) Manual duplex: AWAITING_FLIP has single concise guidance line in status_text; Phase 2 completion stays 1 line
        pdf5 = create_pdf(tmp_path / "md_done.pdf", pages=4)
        o5 = service.handle_file_message(_make_msg(pdf5, msg_id="v33_md"), reply_cb=all_replies.append)
        service.handle_card_callback(CardCallbackEvent("staff_alice", o5.card_out_track_id or "", "print_to:3"))
        service.handle_card_callback(CardCallbackEvent("staff_alice", o5.card_out_track_id or "", "set_duplex:duplex"))
        service.handle_card_callback(CardCallbackEvent("staff_alice", o5.card_out_track_id or "", "confirm_print"))
        assert service.wait_for_idle(timeout=5.0)
        c5_flip = cards.cards_by_id[o5.card_out_track_id]["card_params"]
        assert len(c5_flip["status_text"].splitlines()) == 1
        assert "当前选择" not in c5_flip["status_text"]
        assert "继续打偶数页" in c5_flip["status_text"]
        assert c5_flip["options_text"] == ""
        _assert_clean_text(c5_flip["status_text"])

        service.handle_card_callback(CardCallbackEvent("staff_alice", o5.card_out_track_id or "", "manual_duplex_continue"))
        assert service.wait_for_idle(timeout=5.0)
        c5_done = cards.cards_by_id[o5.card_out_track_id]["card_params"]
        assert c5_done["status_text"] == "已完成（手动双面）"
        assert len(c5_done["status_text"].splitlines()) == 1
        assert c5_done["options_text"] == ""
        _assert_clean_text(c5_done["body"])

        # 6) Manual duplex timeout -> options_text == ""
        pdf6 = create_pdf(tmp_path / "md_exp.pdf", pages=4)
        o6 = service.handle_file_message(_make_msg(pdf6, msg_id="v33_md_exp"), reply_cb=all_replies.append)
        service.handle_card_callback(CardCallbackEvent("staff_alice", o6.card_out_track_id or "", "print_to:3"))
        service.handle_card_callback(CardCallbackEvent("staff_alice", o6.card_out_track_id or "", "set_duplex:duplex"))
        service.handle_card_callback(CardCallbackEvent("staff_alice", o6.card_out_track_id or "", "confirm_print"))
        assert service.wait_for_idle(timeout=5.0)
        service.process_flip_timeouts(now=datetime.now(timezone.utc) + timedelta(minutes=35))
        c6 = cards.cards_by_id[o6.card_out_track_id]["card_params"]
        assert c6["status_text"] == "手动双面超时，偶数页未打印"
        assert c6["options_text"] == ""

        # Every single text receipt emitted is free of leading/trailing whitespace & blank lines
        assert len(all_replies) > 0
        for r in all_replies:
            _assert_clean_text(r)
    finally:
        service.stop_workers()


def test_receipt_cleanup_strips_trailing_newlines_from_backend_errors(tmp_path: Path) -> None:
    """Backend error receipts and direct-fallback receipts strip any trailing newlines/blank lines."""
    cfg = _make_v33_config(tmp_path, template_id="")
    backend = MockPrinterBackend(cfg.mock_prints_dir, fail_with="lp stderr line 1\n\n")
    service = PrintBotService(
        cfg,
        downloader=LocalFileDownloader(),
        backend=backend,
        card_messenger=MockCardMessenger(),
    )
    replies: list[str] = []
    pdf = create_pdf(tmp_path / "err_clean.pdf", pages=2)
    service.handle_file_message(_make_msg(pdf, msg_id="v33_err"), reply_cb=replies.append)
    assert len(replies) >= 2
    for r in replies:
        _assert_clean_text(r)


def test_v34_status_text_line_counts_and_clean_card_text_preserves_single_newline() -> None:
    """v3.4: Step1=2 lines, Step2=2 lines, Flip=1 line, Terminal=1 line; _clean_card_text preserves internal single \\n."""
    from app.cards import _clean_card_text

    assert _clean_card_text("  第一行  \n\n  第二行  \n") == "第一行\n第二行"
    assert _clean_card_text("单行文本\n\n") == "单行文本"
    assert _clean_card_text("   \n  ") == ""

    printers = {
        "1": PrinterConfig("1", "Printer_Office", "办公室打印机", supports_color=True, duplex="auto", default_color="bw", default_duplex="duplex"),
        "2": PrinterConfig("2", "Printer_SiteA", "中登打印机", supports_color=False, duplex="manual", default_color="bw", default_duplex="simplex"),
    }
    job = PrintJob(
        id=101,
        msg_id="m_v34",
        sender_staff_id="staff_alice",
        file_name="测试.pdf",
        file_ext=".pdf",
        file_size=1024,
        page_count=3,
        orientation="portrait",
        printer_id="1",
        printer_name="Printer_Office",
        status=JobStatus.AWAITING_CONFIRM,
        color_mode="bw",
        duplex="duplex",
    )

    s1 = build_selection_card_params(job, printers, timeout_sec=300)
    s2 = build_confirm_card_params(job, printers, printers["1"])
    s_flip = build_awaiting_flip_card_params(job, printers)
    s_term = build_terminal_card_params(job, printers, status_text="已取消打印")

    assert len(s1["status_text"].splitlines()) == 2
    assert len(s2["status_text"].splitlines()) == 2
    assert len(s_flip["status_text"].splitlines()) == 1
    assert len(s_term["status_text"].splitlines()) == 1

    for stage_params in (s1, s2, s_flip, s_term):
        assert "options_text" in stage_params
        assert stage_params["options_text"] == ""


"""Comprehensive v3.1 unit and integration tests: per-printer defaults + two-step confirmation flow.

All tests are 100% mocked (no real DingTalk, printer, or WPS calls).
"""

from __future__ import annotations

import logging
import subprocess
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
    load_config,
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
from app.print_backends import CupsPrinterBackend, MockPrinterBackend
from app.service import PrintBotService
from tests.conftest import create_pdf


def _make_v31_config(
    tmp_path: Path,
    *,
    template_id: str = "tpl_v31",
    default_printer: str = "2",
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
        default_printer=default_printer,
        print_defaults=PrintOptions(),
        limits=LimitsConfig(),
        retention=RetentionConfig(),
        allowed_staff_ids=frozenset({"staff_alice", "staff_bob"}),
        sumatra=SumatraConfig(),
        cups=CupsConfig(),
        card=CardConfig(enabled=True, template_id=template_id),
        selection_timeout_sec=selection_timeout_sec,
        credentials=DingTalkCredentials("cid", "csec", "rcode"),
    )
    cfg.ensure_directories()
    return cfg


def _make_msg(local_path: Path, *, msg_id: str, sender: str = "staff_alice") -> IncomingFileMessage:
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


def test_per_printer_defaults_loaded_from_real_config_and_validated(tmp_path: Path) -> None:
    """config.example.yaml & custom YAML load per-printer default_color and default_duplex accurately."""
    repo_cfg = load_config(config_path=Path("config.example.yaml"), env={})
    assert repo_cfg.printers["1"].default_color == "bw"
    assert repo_cfg.printers["1"].default_duplex == "duplex"
    assert repo_cfg.printers["2"].default_color == "bw"
    assert repo_cfg.printers["2"].default_duplex == "simplex"
    assert repo_cfg.printers["3"].default_color == "bw"
    assert repo_cfg.printers["3"].default_duplex == "simplex"
    assert repo_cfg.default_printer == "1"

    # Invalid default_duplex rejected cleanly
    bad_yaml = tmp_path / "bad.yaml"
    bad_yaml.write_text(
        """
backend: mock
printers:
  "1":
    display_name: "测试机"
    system_name: "TestQ"
    default_duplex: "triplex"
default_printer: "1"
""",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="default_duplex"):
        load_config(config_path=bad_yaml, env={})


def test_step1_step2_flip_terminal_card_visibility_matrix() -> None:
    """Verifies exact visibility matrix & copy across all 4 card stages."""
    printers = {
        "1": PrinterConfig("1", "Printer_Office", "办公室打印机", supports_color=True, duplex="auto", default_color="bw", default_duplex="duplex"),
        "2": PrinterConfig("2", "Printer_SiteA", "中登打印机", supports_color=False, duplex="manual", default_color="bw", default_duplex="simplex"),
        "3": PrinterConfig("3", "Printer_SiteB", "碧桂园打印机", supports_color=False, duplex="manual", default_color="bw", default_duplex="simplex"),
    }
    job = PrintJob(
        id=77,
        msg_id="m_matrix",
        sender_staff_id="staff_alice",
        file_name="方案.pdf",
        file_ext=".pdf",
        file_size=4096,
        page_count=4,
        orientation="portrait",
        printer_id="2",
        printer_name="Printer_SiteA",
        status=JobStatus.AWAITING_CONFIRM,
        color_mode="bw",
        duplex="simplex",
    )

    # Step 1: AWAITING_SELECTION (v3.4: 2-line status_text, options_text=='')
    s1 = build_selection_card_params(job, printers, timeout_sec=300)
    assert s1["flowStatus"] == "3"
    assert s1["content"] == s1["body"]
    assert s1["status_text"] == "请选择打印目标（5 分钟内有效）\n先选择打印机，下一步确认打印选项"
    assert s1["options_text"] == ""
    assert s1["show_buttons"] == "true"
    assert (s1["btn1_visible"], s1["btn2_visible"], s1["btn3_visible"]) == ("true", "true", "true")
    assert (
        s1["btn_color_bw_visible"],
        s1["btn_color_color_visible"],
        s1["btn_duplex_simplex_visible"],
        s1["btn_duplex_duplex_visible"],
    ) == ("false", "false", "false", "false")
    assert s1["btn_confirm_visible"] == "false"
    assert s1["btn_confirm_text"] == "确认打印"
    assert s1["btn_confirm_action"] == "confirm_print"
    assert s1["btn_back_visible"] == "false"
    assert s1["btn_back_text"] == "返回重选"
    assert s1["btn_back_action"] == "back_to_printers"
    assert s1["btn_continue_visible"] == "false"
    assert s1["btn_cancel_visible"] == "true"

    # Step 2: AWAITING_CONFIRM (for 中登打印机, mono + manual duplex, defaults: bw + simplex)
    s2 = build_confirm_card_params(job, printers, printers["2"])
    assert s2["flowStatus"] == "3"
    assert s2["content"] == s2["body"]
    assert s2["status_text"] == "已选：中登打印机\n当前选择：黑白 · 单面"
    assert s2["options_text"] == ""
    assert s2["show_buttons"] == "false"
    assert (s2["btn1_visible"], s2["btn2_visible"], s2["btn3_visible"]) == ("false", "false", "false")
    assert (
        s2["btn_color_bw_visible"],
        s2["btn_color_color_visible"],
        s2["btn_duplex_simplex_visible"],
        s2["btn_duplex_duplex_visible"],
    ) == ("true", "false", "true", "true")
    assert s2["btn_color_bw_text"] == "✓ 黑白"
    assert s2["btn_color_color_text"] == "彩色"
    assert s2["btn_duplex_simplex_text"] == "✓ 单面"
    assert s2["btn_duplex_duplex_text"] == "手动双面"
    assert s2["btn_confirm_visible"] == "true"
    assert s2["btn_back_visible"] == "true"
    assert s2["btn_continue_visible"] == "false"
    assert s2["btn_cancel_visible"] == "true"

    # Stage 3: AWAITING_FLIP
    s3 = build_awaiting_flip_card_params(job, printers)
    assert s3["show_buttons"] == "false"
    assert s3["btn1_visible"] == "false"
    assert s3["btn_color_bw_visible"] == "false"
    assert s3["btn_confirm_visible"] == "false"
    assert s3["btn_back_visible"] == "false"
    assert s3["btn_continue_visible"] == "true"
    assert s3["btn_cancel_visible"] == "true"

    # Stage 4: Terminal
    s4 = build_terminal_card_params(job, printers, status_text="已取消打印")
    assert s4["show_buttons"] == "false"
    assert s4["btn1_visible"] == "false"
    assert s4["btn_color_bw_visible"] == "false"
    assert s4["btn_confirm_visible"] == "false"
    assert s4["btn_back_visible"] == "false"
    assert s4["btn_continue_visible"] == "false"
    assert s4["btn_cancel_visible"] == "false"


def test_two_step_flow_back_to_printers_resets_defaults_and_submits_edited_options(
    tmp_path: Path,
) -> None:
    """Select P1 (bw+duplex) -> toggle color -> back -> select P2 (resets to bw+simplex) -> toggle duplex -> confirm."""
    captured_cmds: list[list[str]] = []

    def fake_runner(cmd, **kwargs):
        captured_cmds.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="request id is Q-9 (1 file(s))\n", stderr="")

    cfg = _make_v31_config(tmp_path)
    cups_backend = CupsPrinterBackend(lp_command="lp", runner=fake_runner)
    cards = MockCardMessenger()
    service = PrintBotService(
        cfg,
        downloader=LocalFileDownloader(),
        backend=cups_backend,
        card_messenger=cards,
    )
    service.start_workers()
    try:
        replies: list[str] = []
        pdf = create_pdf(tmp_path / "two_step_flow.pdf", pages=4)
        out = service.handle_file_message(
            _make_msg(pdf, msg_id="v31_flow_1"), reply_cb=replies.append
        )
        tid = out.card_out_track_id
        assert tid is not None and out.job is not None
        assert out.job.status == JobStatus.AWAITING_SELECTION
        orig_expires = out.job.selection_expires_at

        # 1) Select Printer 1 (HP: default bw + duplex)
        cb_p1 = service.handle_card_callback(
            CardCallbackEvent("staff_alice", tid, "print_to:1")
        )
        assert cb_p1.handled is True
        assert cb_p1.job.status == JobStatus.AWAITING_CONFIRM
        assert cb_p1.job.printer_id == "1"
        assert cb_p1.job.color_mode == "bw"
        assert cb_p1.job.duplex == "duplex"
        assert cb_p1.job.selection_expires_at == orig_expires
        assert cards.cards_by_id[tid]["card_params"]["status_text"] == "已选：办公室打印机\n当前选择：黑白 · 双面"
        assert cards.cards_by_id[tid]["card_params"]["options_text"] == ""

        # 2) Toggle color to 'color' while in Step 2
        cb_col = service.handle_card_callback(
            CardCallbackEvent("staff_alice", tid, "set_color:color")
        )
        assert cb_col.handled is True
        assert cb_col.job.color_mode == "color"
        assert cards.cards_by_id[tid]["card_params"]["status_text"] == "已选：办公室打印机\n当前选择：彩色 · 双面"

        # 3) Click back_to_printers -> back to Step 1, printer cleared, expiry preserved
        cb_back = service.handle_card_callback(
            CardCallbackEvent("staff_alice", tid, "back_to_printers")
        )
        assert cb_back.handled is True
        assert cb_back.job.status == JobStatus.AWAITING_SELECTION
        assert cb_back.job.printer_id == ""
        assert cb_back.job.printer_name == ""
        assert cb_back.job.selection_expires_at == orig_expires
        p_back = cards.cards_by_id[tid]["card_params"]
        assert p_back["btn1_visible"] == "true"
        assert p_back["btn_confirm_visible"] == "false"
        assert p_back["btn_back_visible"] == "false"
        assert p_back["status_text"] == "请选择打印目标（5 分钟内有效）\n先选择打印机，下一步确认打印选项"
        assert p_back["options_text"] == ""

        # 4) Select Printer 3 (碧桂园: default bw + simplex) -> options MUST reset to bw + simplex (NOT color + duplex!)
        cb_p3 = service.handle_card_callback(
            CardCallbackEvent("staff_alice", tid, "print_to:3")
        )
        assert cb_p3.handled is True
        assert cb_p3.job.status == JobStatus.AWAITING_CONFIRM
        assert cb_p3.job.printer_id == "3"
        assert cb_p3.job.color_mode == "bw"
        assert cb_p3.job.duplex == "simplex"
        assert cb_p3.job.selection_expires_at == orig_expires
        p_p3 = cards.cards_by_id[tid]["card_params"]
        assert p_p3["status_text"] == "已选：碧桂园打印机\n当前选择：黑白 · 单面"
        assert p_p3["options_text"] == ""
        assert p_p3["btn_duplex_simplex_text"] == "✓ 单面"
        assert p_p3["btn_color_bw_text"] == "✓ 黑白"

        # 5) On mono Printer 3: set_color:color is rejected (v3.2 defense), set_duplex:duplex succeeds -> manual duplex odd pages
        rej_col = service.handle_card_callback(CardCallbackEvent("staff_alice", tid, "set_color:color"))
        assert rej_col.handled is False
        assert rej_col.reason == "color_not_supported"
        cb_dup = service.handle_card_callback(CardCallbackEvent("staff_alice", tid, "set_duplex:duplex"))
        assert cb_dup.handled is True
        assert cards.cards_by_id[tid]["card_params"]["btn_duplex_duplex_text"] == "✓ 手动双面"
        cb_ok = service.handle_card_callback(
            CardCallbackEvent("staff_alice", tid, "confirm_print")
        )
        assert cb_ok.handled is True
        assert service.wait_for_idle(timeout=5.0)

        job_mid = service.queue.get_by_id(out.job.id)
        assert job_mid.status == JobStatus.AWAITING_FLIP
        assert job_mid.effective_color == "bw"
        assert job_mid.color_fallback is False
        assert len(captured_cmds) == 1
        assert "Printer_SiteB" in captured_cmds[0]
        assert "page-set=odd" in captured_cmds[0]
        assert "print-color-mode=monochrome" in captured_cmds[0]
        assert any("奇数页已提交" in r and "继续打偶数页" in r for r in replies)

        # 6) Verify cancel also works in Step 2 (AWAITING_CONFIRM)
        pdf2 = create_pdf(tmp_path / "cancel_step2.pdf", pages=2)
        out2 = service.handle_file_message(_make_msg(pdf2, msg_id="v31_can_s2"))
        src2 = Path(out2.job.source_path)
        service.handle_card_callback(
            CardCallbackEvent("staff_alice", out2.card_out_track_id or "", "print_to:1")
        )
        assert service.queue.get_by_id(out2.job.id).status == JobStatus.AWAITING_CONFIRM
        cb_can2 = service.handle_card_callback(
            CardCallbackEvent("staff_alice", out2.card_out_track_id or "", "cancel")
        )
        assert cb_can2.handled is True
        assert service.queue.get_by_id(out2.job.id).status == JobStatus.CANCELLED
        assert not src2.exists()
        assert cards.cards_by_id[out2.card_out_track_id]["card_params"]["status_text"] == "已取消打印"
    finally:
        service.stop_workers()


def test_wrong_stage_callbacks_rejected_and_logged_and_shared_expiry_window(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Wrong-stage callbacks are ignored & logged; Step 1 and Step 2 share one 5-minute expiry window."""
    cfg = _make_v31_config(tmp_path, selection_timeout_sec=300)
    cards = MockCardMessenger()
    backend = MockPrinterBackend(cfg.mock_prints_dir)
    service = PrintBotService(
        cfg,
        downloader=LocalFileDownloader(),
        backend=backend,
        card_messenger=cards,
    )

    pdf = create_pdf(tmp_path / "stage_guard.pdf", pages=2)
    out = service.handle_file_message(_make_msg(pdf, msg_id="v31_guard_1"))
    tid = out.card_out_track_id
    assert tid is not None and out.job is not None
    orig_expires = out.job.selection_expires_at
    assert orig_expires is not None
    t0 = datetime.fromisoformat(orig_expires) - timedelta(seconds=300)

    # Wrong-stage callbacks in Step 1 (AWAITING_SELECTION)
    with caplog.at_level(logging.WARNING, logger="dingtalk_print_bot.service"):
        for bad_act in ("confirm_print", "back_to_printers", "set_color:color", "set_duplex:simplex", "manual_duplex_continue"):
            res = service.handle_card_callback(
                CardCallbackEvent("staff_alice", tid, bad_act),
                now=t0 + timedelta(seconds=10),
            )
            assert res.handled is False
            assert res.reason == f"invalid_action_in_awaiting_selection:{bad_act}"
    assert "忽略错阶段卡片回调" in caplog.text
    assert service.queue.get_by_id(out.job.id).status == JobStatus.AWAITING_SELECTION

    # Enter Step 2 at t0 + 180s (3 min): expiry window MUST NOT reset!
    cb_sel = service.handle_card_callback(
        CardCallbackEvent("staff_alice", tid, "print_to:2"),
        now=t0 + timedelta(seconds=180),
    )
    assert cb_sel.handled is True
    assert cb_sel.job.status == JobStatus.AWAITING_CONFIRM
    assert cb_sel.job.selection_expires_at == orig_expires

    # Wrong-stage & cross-user callbacks in Step 2 (AWAITING_CONFIRM)
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="dingtalk_print_bot.service"):
        res_p = service.handle_card_callback(
            CardCallbackEvent("staff_alice", tid, "print_to:1"),
            now=t0 + timedelta(seconds=200),
        )
        assert res_p.handled is False
        assert res_p.reason == "invalid_action_in_awaiting_confirm:print_to:1"

        res_cont = service.handle_card_callback(
            CardCallbackEvent("staff_alice", tid, "manual_duplex_continue"),
            now=t0 + timedelta(seconds=205),
        )
        assert res_cont.handled is False
        assert res_cont.reason == "invalid_action_in_awaiting_confirm:manual_duplex_continue"
    assert "忽略错阶段卡片回调" in caplog.text

    res_bob = service.handle_card_callback(
        CardCallbackEvent("staff_bob", tid, "confirm_print"),
        now=t0 + timedelta(seconds=210),
    )
    assert res_bob.handled is False
    assert res_bob.reason == "unauthorized"

    # At t0 + 301s (past original 5-min window, even though only 121s since entering Step 2) -> EXPIRED!
    src_path = Path(out.job.source_path)
    res_late = service.handle_card_callback(
        CardCallbackEvent("staff_alice", tid, "confirm_print"),
        now=t0 + timedelta(seconds=301),
    )
    assert res_late.handled is False
    assert res_late.reason == "expired"
    assert service.queue.get_by_id(out.job.id).status == JobStatus.EXPIRED
    assert not src_path.exists()
    assert len(backend.calls) == 0

    # Also verify background timeout scanner & restart recovery expire AWAITING_CONFIRM jobs past window
    pdf2 = create_pdf(tmp_path / "bg_exp_step2.pdf", pages=2)
    out2 = service.handle_file_message(_make_msg(pdf2, msg_id="v31_bg_exp"))
    service.handle_card_callback(
        CardCallbackEvent("staff_alice", out2.card_out_track_id or "", "print_to:1")
    )
    assert service.queue.get_by_id(out2.job.id).status == JobStatus.AWAITING_CONFIRM
    future = datetime.now(timezone.utc) + timedelta(seconds=310)
    assert service.expire_timed_out_selections(now=future) == 1
    assert service.queue.get_by_id(out2.job.id).status == JobStatus.EXPIRED


def test_direct_fallback_uses_default_printer_own_defaults(tmp_path: Path) -> None:
    """Unconfigured card fallback on default printer 2 (中登) uses its defaults (bw + simplex), never AWAITING_FLIP."""
    cfg = _make_v31_config(tmp_path, template_id="", default_printer="2")
    backend = MockPrinterBackend(cfg.mock_prints_dir)
    service = PrintBotService(
        cfg,
        downloader=LocalFileDownloader(),
        backend=backend,
        card_messenger=MockCardMessenger(),
    )
    service.start_workers()
    try:
        replies: list[str] = []
        pdf = create_pdf(tmp_path / "fb_v31.pdf", pages=3)
        out = service.handle_file_message(
            _make_msg(pdf, msg_id="v31_fb_1"), reply_cb=replies.append
        )
        assert service.wait_for_idle(timeout=5.0)
        job = service.queue.get_by_id(out.job.id)
        assert job.status == JobStatus.DONE
        assert job.printer_id == "2"
        assert job.color_mode == "bw"
        assert job.duplex == "simplex"
        assert job.duplex_phase == "none"
        assert backend.calls[0]["options"]["color_mode"] == "bw"
        assert backend.calls[0]["options"]["duplex"] is False
        assert backend.calls[0]["options"]["page_set"] is None
        assert any("黑白 · 单面" in r for r in replies)
    finally:
        service.stop_workers()

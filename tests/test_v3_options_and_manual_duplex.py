"""Comprehensive v3 unit and integration tests: color/duplex options, fallback, and manual duplex.

All tests are 100% mocked (no real DingTalk, printer, or WPS calls).
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

from app.bot import DingTalkUserNotifier
from app.cards import MockCardMessenger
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
)
from app.print_backends import CupsPrinterBackend, MockPrinterBackend
from app.queue import JobQueue
from app.service import PrintBotService
from tests.conftest import create_pdf


def _make_v3_config(
    tmp_path: Path,
    *,
    template_id: str = "tpl_v3",
    default_printer: str = "2",
    flip_remind_sec: int = 600,
    flip_timeout_sec: int = 1800,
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
        selection_timeout_sec=300,
        flip_remind_sec=flip_remind_sec,
        flip_timeout_sec=flip_timeout_sec,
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


def test_v3_defaults_bw_and_duplex_and_option_toggling(tmp_path: Path) -> None:
    """Step 1 hides options; selecting Printer 1 enters Step 2 with bw + duplex; toggling updates card without changing expiry."""
    cfg = _make_v3_config(tmp_path)
    cards = MockCardMessenger()
    service = PrintBotService(
        cfg,
        downloader=LocalFileDownloader(),
        backend=MockPrinterBackend(cfg.mock_prints_dir),
        card_messenger=cards,
    )

    pdf = create_pdf(tmp_path / "defaults.pdf", pages=3)
    out = service.handle_file_message(_make_msg(pdf, msg_id="v3_def_1"))
    assert out.job is not None and out.card_out_track_id is not None
    orig_expires = out.job.selection_expires_at

    # Step 1 card params check: only printers & cancel visible; status_text has 2 lines (v3.4)
    p0 = cards.cards_by_id[out.card_out_track_id]["card_params"]
    assert p0["flowStatus"] == "3"
    assert p0["status_text"].splitlines() == [
        "请选择打印目标（5 分钟内有效）",
        "先选择打印机，下一步确认打印选项",
    ]
    assert p0["options_text"] == ""
    assert p0["btn1_visible"] == "true"
    assert p0["btn_color_bw_visible"] == "false"
    assert p0["btn_duplex_duplex_visible"] == "false"
    assert p0["btn_confirm_visible"] == "false"
    assert p0["btn_back_visible"] == "false"
    assert p0["btn_continue_visible"] == "false"
    assert p0["btn_cancel_visible"] == "true"

    # Select Printer 1 (defaults: bw + duplex) -> Step 2 (AWAITING_CONFIRM)
    cb_sel = service.handle_card_callback(
        CardCallbackEvent("staff_alice", out.card_out_track_id, "print_to:1")
    )
    assert cb_sel.handled is True
    assert cb_sel.job.status == JobStatus.AWAITING_CONFIRM
    assert cb_sel.job.color_mode == "bw"
    assert cb_sel.job.duplex == "duplex"
    assert cb_sel.job.selection_expires_at == orig_expires

    p_step2 = cards.cards_by_id[out.card_out_track_id]["card_params"]
    assert p_step2["status_text"] == "已选：办公室打印机\n当前选择：黑白 · 双面"
    assert p_step2["options_text"] == ""
    assert p_step2["btn_color_bw_text"] == "✓ 黑白"
    assert p_step2["btn_color_color_text"] == "彩色"
    assert p_step2["btn_duplex_simplex_text"] == "单面"
    assert p_step2["btn_duplex_duplex_text"] == "✓ 自动双面"
    assert p_step2["btn_color_bw_visible"] == "true"
    assert p_step2["btn_color_color_visible"] == "true"
    assert p_step2["btn_duplex_duplex_visible"] == "true"
    assert p_step2["btn_confirm_visible"] == "true"
    assert p_step2["btn_back_visible"] == "true"
    assert p_step2["btn1_visible"] == "false"

    # Cross-user option toggle rejected
    bad = service.handle_card_callback(
        CardCallbackEvent("staff_bob", out.card_out_track_id, "set_color:color")
    )
    assert bad.handled is False
    assert bad.reason == "unauthorized"

    # Toggle color -> color
    cb1 = service.handle_card_callback(
        CardCallbackEvent("staff_alice", out.card_out_track_id, "set_color:color")
    )
    assert cb1.handled is True
    assert cb1.job.color_mode == "color"
    assert cb1.job.duplex == "duplex"
    assert cb1.job.status == JobStatus.AWAITING_CONFIRM
    assert cb1.job.selection_expires_at == orig_expires
    p1 = cards.cards_by_id[out.card_out_track_id]["card_params"]
    assert p1["status_text"] == "已选：办公室打印机\n当前选择：彩色 · 双面"
    assert p1["btn_color_color_text"] == "✓ 彩色"
    assert p1["btn_color_bw_text"] == "黑白"

    # Toggle duplex -> simplex
    cb2 = service.handle_card_callback(
        CardCallbackEvent("staff_alice", out.card_out_track_id, "set_duplex:simplex")
    )
    assert cb2.handled is True
    assert cb2.job.duplex == "simplex"
    assert cb2.job.selection_expires_at == orig_expires
    p2 = cards.cards_by_id[out.card_out_track_id]["card_params"]
    assert p2["status_text"] == "已选：办公室打印机\n当前选择：彩色 · 单面"
    assert p2["btn_duplex_simplex_text"] == "✓ 单面"
    assert p2["btn_duplex_duplex_text"] == "自动双面"


def test_hp_color_auto_duplex_and_mono_printer_color_fallback_lp_args(
    tmp_path: Path,
) -> None:
    """HP gets ColorModel=RGB + sides=two-sided-long-edge; mono printer falls back to bw with explicit receipt."""
    captured_cmds: list[list[str]] = []

    def fake_runner(cmd, **kwargs):
        captured_cmds.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="request id is Q-1 (1 file(s))\n", stderr="")

    cfg = _make_v3_config(tmp_path)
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
        # 1) Printer_Office: Step 1 select Printer 1 (defaults: bw + duplex), Step 2 switch to color & confirm
        replies_hp: list[str] = []
        pdf_hp = create_pdf(tmp_path / "hp_color.pdf", pages=3)
        o_hp = service.handle_file_message(
            _make_msg(pdf_hp, msg_id="v3_hp_1"), reply_cb=replies_hp.append
        )
        service.handle_card_callback(
            CardCallbackEvent("staff_alice", o_hp.card_out_track_id or "", "print_to:1")
        )
        service.handle_card_callback(
            CardCallbackEvent("staff_alice", o_hp.card_out_track_id or "", "set_color:color")
        )
        cb_hp = service.handle_card_callback(
            CardCallbackEvent("staff_alice", o_hp.card_out_track_id or "", "confirm_print")
        )
        assert cb_hp.handled is True
        assert service.wait_for_idle(timeout=5.0)

        job_hp = service.queue.get_by_id(o_hp.job.id)
        assert job_hp.status == JobStatus.DONE
        assert job_hp.effective_color == "color"
        assert job_hp.color_fallback is False
        hp_cmd = captured_cmds[0]
        assert "-d" in hp_cmd and "Printer_Office" in hp_cmd
        assert "sides=two-sided-long-edge" in hp_cmd
        assert "print-color-mode=color" in hp_cmd
        assert "ColorModel=RGB" in hp_cmd
        assert not any(a.startswith("page-set=") for a in hp_cmd)
        assert any("彩色 · 自动双面" in r for r in replies_hp)
        assert all("不支持彩色" not in r and "打印成功" not in r for r in replies_hp)

        # 2) Printer_SiteB (supports_color=False, default simplex):
        #    Step 2 rejects set_color:color callback (v3.2 defense), AND even if DB has color_mode='color',
        #    defense-in-depth color fallback still resolves to bw with explicit receipt.
        replies_bgy: list[str] = []
        pdf_bgy = create_pdf(tmp_path / "bgy_fallback.pdf", pages=2)
        o_bgy = service.handle_file_message(
            _make_msg(pdf_bgy, msg_id="v3_bgy_1"), reply_cb=replies_bgy.append
        )
        service.handle_card_callback(
            CardCallbackEvent("staff_alice", o_bgy.card_out_track_id or "", "print_to:3")
        )
        rejected_color = service.handle_card_callback(
            CardCallbackEvent("staff_alice", o_bgy.card_out_track_id or "", "set_color:color")
        )
        assert rejected_color.handled is False
        assert rejected_color.reason == "color_not_supported"
        # Exercise defense-in-depth fallback path at print resolution time
        service.queue.update_options_if_awaiting(o_bgy.job.id, color_mode="color")
        service.handle_card_callback(
            CardCallbackEvent("staff_alice", o_bgy.card_out_track_id or "", "confirm_print")
        )
        assert service.wait_for_idle(timeout=5.0)

        job_bgy = service.queue.get_by_id(o_bgy.job.id)
        assert job_bgy.status == JobStatus.DONE
        assert job_bgy.color_mode == "color"
        assert job_bgy.effective_color == "bw"
        assert job_bgy.color_fallback is True
        bgy_cmd = captured_cmds[1]
        assert "Printer_SiteB" in bgy_cmd
        assert "sides=one-sided" in bgy_cmd
        assert "print-color-mode=monochrome" in bgy_cmd
        assert "ColorModel=Gray" in bgy_cmd
        assert any("该打印机不支持彩色，已按黑白打印" in r for r in replies_bgy)
        bgy_card = cards.cards_by_id[o_bgy.card_out_track_id]["card_params"]
        assert "该打印机不支持彩色，已按黑白打印" in bgy_card["status_text"]
    finally:
        service.stop_workers()


def test_manual_duplex_two_phase_queue_release_and_page_set_args(tmp_path: Path) -> None:
    """Manual duplex runs odd -> AWAITING_FLIP (releasing FIFO) -> continue -> even -> DONE."""
    captured_cmds: list[list[str]] = []

    def fake_runner(cmd, **kwargs):
        captured_cmds.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="request id is BGY-1 (1 file(s))\n", stderr="")

    cfg = _make_v3_config(tmp_path)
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
        alice_replies: list[str] = []
        pdf_4p = create_pdf(tmp_path / "manual_4p.pdf", pages=4)
        o_alice = service.handle_file_message(
            _make_msg(pdf_4p, msg_id="v3_md_1", sender="staff_alice"),
            reply_cb=alice_replies.append,
        )
        # Step 1: select Printer 3 (manual duplex, default simplex) -> Step 2: switch to duplex & confirm
        service.handle_card_callback(
            CardCallbackEvent("staff_alice", o_alice.card_out_track_id or "", "print_to:3")
        )
        service.handle_card_callback(
            CardCallbackEvent("staff_alice", o_alice.card_out_track_id or "", "set_duplex:duplex")
        )
        cb_p1 = service.handle_card_callback(
            CardCallbackEvent("staff_alice", o_alice.card_out_track_id or "", "confirm_print")
        )
        assert cb_p1.handled is True
        assert service.wait_for_idle(timeout=5.0)

        # Phase 1 completed: odd pages printed with page-set=odd (NO page-ranges), job is AWAITING_FLIP
        job_mid = service.queue.get_by_id(o_alice.job.id)
        assert job_mid.status == JobStatus.AWAITING_FLIP
        assert job_mid.duplex_phase == "odd_done"
        assert len(captured_cmds) == 1
        assert "page-set=odd" in captured_cmds[0]
        assert not any("page-ranges" in a for a in captured_cmds[0])

        # Card is in AWAITING_FLIP state: single concise guidance line, continue & cancel visible
        flip_card = cards.cards_by_id[o_alice.card_out_track_id]["card_params"]
        assert flip_card["status_text"] == "奇数页已提交，请将纸翻面放回纸盒后点「继续打偶数页」（30 分钟内有效）"
        assert "\n" not in flip_card["status_text"]
        assert flip_card["options_text"] == ""
        assert flip_card["btn_continue_visible"] == "true"
        assert flip_card["btn_cancel_visible"] == "true"
        assert flip_card["show_buttons"] == "false"
        assert flip_card["btn1_visible"] == "false"
        assert flip_card["btn_color_bw_visible"] == "false"
        assert flip_card["btn_duplex_duplex_visible"] == "false"
        assert flip_card["btn_confirm_visible"] == "false"
        assert flip_card["btn_back_visible"] == "false"

        # User received text reminder with flip guidance & continue button hint
        assert len(alice_replies) == 1
        assert "奇数页已提交" in alice_replies[0]
        assert "继续打偶数页" in alice_replies[0]

        # Printer 3's FIFO queue MUST be free: Bob's 1-page job (switched to duplex) prints immediately without waiting!
        bob_replies: list[str] = []
        pdf_bob = create_pdf(tmp_path / "bob_1p.pdf", pages=1)
        o_bob = service.handle_file_message(
            _make_msg(pdf_bob, msg_id="v3_bob_free", sender="staff_bob"),
            reply_cb=bob_replies.append,
        )
        service.handle_card_callback(
            CardCallbackEvent("staff_bob", o_bob.card_out_track_id or "", "print_to:3")
        )
        service.handle_card_callback(
            CardCallbackEvent("staff_bob", o_bob.card_out_track_id or "", "set_duplex:duplex")
        )
        service.handle_card_callback(
            CardCallbackEvent("staff_bob", o_bob.card_out_track_id or "", "confirm_print")
        )
        assert service.wait_for_idle(timeout=5.0)
        assert service.queue.get_by_id(o_bob.job.id).status == JobStatus.DONE
        # Single-page skip note verified for Bob's 1-page job!
        assert any("单页，无需翻纸" in r for r in bob_replies)
        assert not any("page-set=" in a for a in captured_cmds[1])

        # Bob cannot click Continue on Alice's card
        unauth = service.handle_card_callback(
            CardCallbackEvent("staff_bob", o_alice.card_out_track_id or "", "manual_duplex_continue")
        )
        assert unauth.handled is False
        assert unauth.reason == "unauthorized"

        # Phase 2: Alice clicks manual_duplex_continue -> even pages printed with page-set=even -> DONE
        cb_p2 = service.handle_card_callback(
            CardCallbackEvent("staff_alice", o_alice.card_out_track_id or "", "manual_duplex_continue")
        )
        assert cb_p2.handled is True
        assert service.wait_for_idle(timeout=5.0)

        job_final = service.queue.get_by_id(o_alice.job.id)
        assert job_final.status == JobStatus.DONE
        assert job_final.duplex_phase == "even_done"
        assert len(captured_cmds) == 3
        assert "page-set=even" in captured_cmds[2]
        assert "print-color-mode=monochrome" in captured_cmds[2]
        assert not any("page-ranges" in a for a in captured_cmds[2])

        final_card = cards.cards_by_id[o_alice.card_out_track_id]["card_params"]
        assert final_card["status_text"] == "已完成（手动双面）"
        assert final_card["btn_continue_visible"] == "false"
        assert final_card["btn_cancel_visible"] == "false"
        assert any("偶数页已提交" in r and "手动双面完成" in r for r in alice_replies)
        assert all("打印成功" not in r for r in alice_replies + bob_replies)
    finally:
        service.stop_workers()


def test_brlaser_manual_duplex_passes_page_set_to_cgpdftoraster(tmp_path: Path) -> None:
    """Printer 2 (brlaser) passes page-set=odd / page-set=even to cgpdftoraster."""
    pdf = create_pdf(tmp_path / "br_md.pdf", pages=4)
    fake_cg = tmp_path / "cgpdftoraster"
    fake_br = tmp_path / "rastertobrlaser"
    fake_ppd = tmp_path / "br1600.ppd"
    for f in (fake_cg, fake_br, fake_ppd):
        f.write_text("stub", encoding="utf-8")

    cg_opts_seen: list[str] = []

    def fake_runner(cmd, **kwargs):
        if cmd[0] == str(fake_cg):
            cg_opts_seen.append(cmd[5])
            return subprocess.CompletedProcess(cmd, 0, stdout=b"RASTER", stderr=b"")
        if cmd[0] == str(fake_br):
            return subprocess.CompletedProcess(cmd, 0, stdout=b"\x1b%-12345X@PJL\nOK", stderr=b"")
        return subprocess.CompletedProcess(cmd, 0, stdout="请求id是Printer_SiteA-20（1个文件）", stderr="")

    backend = CupsPrinterBackend(
        brlaser_filter_path=str(fake_br),
        brlaser_ppd_path=str(fake_ppd),
        cgpdftoraster_path=str(fake_cg),
        runner=fake_runner,
    )
    p2 = PrinterConfig("2", "Printer_SiteA", "中登打印机", driver="brlaser", duplex="manual")
    backend.print_pdf(pdf, p2, PrintOptions(color_mode="bw", page_set="odd"))
    backend.print_pdf(pdf, p2, PrintOptions(color_mode="bw", page_set="even"))

    assert "page-set=odd" in cg_opts_seen[0]
    assert "page-set=even" in cg_opts_seen[1]


def test_awaiting_flip_10min_reminder_once_and_30min_expiry_and_cancel(
    tmp_path: Path,
) -> None:
    """Tests 10-min single reminder, 30-min timeout expiry + cleanup, and cancel during AWAITING_FLIP."""
    cfg = _make_v3_config(tmp_path, flip_remind_sec=600, flip_timeout_sec=1800)
    cards = MockCardMessenger()
    notifier_msgs: list[tuple[str, str]] = []
    service = PrintBotService(
        cfg,
        downloader=LocalFileDownloader(),
        backend=MockPrinterBackend(cfg.mock_prints_dir),
        card_messenger=cards,
        user_notifier=lambda staff, text: notifier_msgs.append((staff, text)),
    )
    service.start_workers()
    try:
        # Job A: timeout path (10m remind once -> 30m expire)
        replies_a: list[str] = []
        pdf_a = create_pdf(tmp_path / "flip_timeout.pdf", pages=4)
        o_a = service.handle_file_message(
            _make_msg(pdf_a, msg_id="v3_flip_exp"), reply_cb=replies_a.append
        )
        service.handle_card_callback(
            CardCallbackEvent("staff_alice", o_a.card_out_track_id or "", "print_to:3")
        )
        service.handle_card_callback(
            CardCallbackEvent("staff_alice", o_a.card_out_track_id or "", "set_duplex:duplex")
        )
        service.handle_card_callback(
            CardCallbackEvent("staff_alice", o_a.card_out_track_id or "", "confirm_print")
        )
        assert service.wait_for_idle(timeout=5.0)
        job_a = service.queue.get_by_id(o_a.job.id)
        assert job_a.status == JobStatus.AWAITING_FLIP
        src_a = Path(job_a.source_path)
        assert src_a.is_file()

        now = datetime.now(timezone.utc)
        # 5 min: nothing
        assert service.process_flip_timeouts(now=now + timedelta(minutes=5)) == (0, 0)
        # 11 min: reminded ONCE
        assert service.process_flip_timeouts(now=now + timedelta(minutes=11)) == (1, 0)
        assert any("10 分钟" in r for r in replies_a)
        count_after_first = len(replies_a)
        # 15 min: NOT reminded again
        assert service.process_flip_timeouts(now=now + timedelta(minutes=15)) == (0, 0)
        assert len(replies_a) == count_after_first

        # 31 min: expired + file cleaned + card updated + text notified
        assert service.process_flip_timeouts(now=now + timedelta(minutes=31)) == (0, 1)
        assert service.queue.get_by_id(o_a.job.id).status == JobStatus.EXPIRED
        assert not src_a.exists()
        assert (
            cards.cards_by_id[o_a.card_out_track_id]["card_params"]["status_text"]
            == "手动双面超时，偶数页未打印"
        )
        assert any("手动双面已超时" in r for r in replies_a)

        # Job B: cancel during AWAITING_FLIP
        pdf_b = create_pdf(tmp_path / "flip_cancel.pdf", pages=3)
        o_b = service.handle_file_message(_make_msg(pdf_b, msg_id="v3_flip_can"))
        service.handle_card_callback(
            CardCallbackEvent("staff_alice", o_b.card_out_track_id or "", "print_to:3")
        )
        service.handle_card_callback(
            CardCallbackEvent("staff_alice", o_b.card_out_track_id or "", "set_duplex:duplex")
        )
        service.handle_card_callback(
            CardCallbackEvent("staff_alice", o_b.card_out_track_id or "", "confirm_print")
        )
        assert service.wait_for_idle(timeout=5.0)
        job_b = service.queue.get_by_id(o_b.job.id)
        assert job_b.status == JobStatus.AWAITING_FLIP
        src_b = Path(job_b.source_path)

        cb_can = service.handle_card_callback(
            CardCallbackEvent("staff_alice", o_b.card_out_track_id or "", "cancel")
        )
        assert cb_can.handled is True
        assert service.queue.get_by_id(o_b.job.id).status == JobStatus.CANCELLED
        assert not src_b.exists()
        b_card = cards.cards_by_id[o_b.card_out_track_id]["card_params"]
        assert "已取消打印" in b_card["status_text"]
        assert b_card["btn_continue_visible"] == "false"
        assert b_card["btn_cancel_visible"] == "false"
    finally:
        service.stop_workers()


def test_card_fallback_on_manual_duplex_printer_prints_simplex_bw_directly(
    tmp_path: Path,
) -> None:
    """When card fails on default manual-duplex printer, falls back to bw + simplex without AWAITING_FLIP."""
    cfg = _make_v3_config(tmp_path, template_id="tpl_v3", default_printer="2")
    backend = MockPrinterBackend(cfg.mock_prints_dir)
    service = PrintBotService(
        cfg,
        downloader=LocalFileDownloader(),
        backend=backend,
        card_messenger=MockCardMessenger(fail_send="API down"),
    )
    service.start_workers()
    try:
        replies: list[str] = []
        pdf = create_pdf(tmp_path / "fallback_4p.pdf", pages=4)
        out = service.handle_file_message(
            _make_msg(pdf, msg_id="v3_fb_simplex"), reply_cb=replies.append
        )
        assert service.wait_for_idle(timeout=5.0)

        final_job = service.queue.get_by_id(out.job.id)
        assert final_job.status == JobStatus.DONE
        assert final_job.effective_color == "bw"
        assert final_job.duplex == "simplex"
        assert final_job.duplex_phase == "none"
        assert len(backend.calls) == 1
        assert backend.calls[0]["options"]["color_mode"] == "bw"
        assert backend.calls[0]["options"]["duplex"] is False
        assert backend.calls[0]["options"]["page_set"] is None
        assert len(replies) == 1
        assert "黑白 · 单面" in replies[0]
    finally:
        service.stop_workers()


def test_v3_config_capabilities_and_dingtalk_user_notifier(tmp_path: Path) -> None:
    """Verifies supports_color & duplex parsing from YAML and DingTalkUserNotifier HTTP call."""
    cfg_file = tmp_path / "v3_cfg.yaml"
    cfg_file.write_text(
        """
backend: cups
printers:
  "1":
    display_name: "办公室打印机"
    system_name: "Printer_Office"
    supports_color: true
    duplex: "auto"
  "2":
    display_name: "中登打印机"
    system_name: "Printer_SiteA"
    driver: "brlaser"
    supports_color: false
    duplex: "manual"
  "3":
    display_name: "碧桂园打印机"
    system_name: "Printer_SiteB"
    supports_color: false
    duplex: "manual"
default_printer: "2"
""",
        encoding="utf-8",
    )
    cfg = load_config(config_path=cfg_file, env={})
    assert cfg.printers["1"].supports_color is True
    assert cfg.printers["1"].duplex == "auto"
    assert cfg.printers["2"].supports_color is False
    assert cfg.printers["2"].duplex == "manual"
    assert cfg.printers["3"].supports_color is False
    assert cfg.printers["3"].duplex == "manual"

    sent: list[dict] = []

    def handler(req: httpx.Request) -> httpx.Response:
        assert req.url.path == "/v1.0/robot/oToMessages/batchSend"
        assert req.headers["x-acs-dingtalk-access-token"] == "tok_xyz"
        sent.append(json.loads(req.content))
        return httpx.Response(200, json={"processQueryKey": "k1"})

    notifier = DingTalkUserNotifier(
        lambda: "tok_xyz",
        robot_code="bot_code_1",
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    notifier("staff_alice", "请翻纸后点击继续")
    assert len(sent) == 1
    assert sent[0]["robotCode"] == "bot_code_1"
    assert sent[0]["userIds"] == ["staff_alice"]
    assert sent[0]["msgKey"] == "sampleText"
    assert json.loads(sent[0]["msgParam"])["content"] == "请翻纸后点击继续"


def test_sqlite_v2_to_v3_migration_preserves_rows(tmp_path: Path) -> None:
    """Migrating a v2 SQLite DB adds v3 option/flip columns without losing existing rows."""
    db_path = tmp_path / "v2_old.db"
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
            card_out_track_id TEXT,
            selection_expires_at TEXT,
            queued_at TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            completed_at TEXT,
            cleanup_at TEXT,
            cleaned_up INTEGER NOT NULL DEFAULT 0
        );
        INSERT INTO print_jobs (
            msg_id, sender_staff_id, file_name, file_ext, printer_id, printer_name,
            status, created_at, updated_at
        ) VALUES (
            'v2_old_1', 'staff_alice', 'old.pdf', '.pdf', '1', 'Printer_Office',
            'done', '2026-12-02T00:00:00+00:00', '2026-12-02T00:00:00+00:00'
        );
        """
    )
    conn.commit()
    conn.close()

    q = JobQueue(db_path, work_dir=tmp_path)
    old = q.get_by_msg_id("v2_old_1")
    assert old is not None
    assert old.color_mode == "bw"
    assert old.duplex == "duplex"
    assert old.duplex_phase == "none"

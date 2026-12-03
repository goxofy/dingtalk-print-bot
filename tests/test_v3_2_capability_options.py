"""v3.2 unit & integration tests: Step 2 option labels and visibility adapted to printer capabilities.

All tests are 100% mocked (no real DingTalk, printer, or WPS calls).
"""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from app.cards import MockCardMessenger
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
    PrintOptions,
)
from app.print_backends import MockPrinterBackend
from app.service import PrintBotService
from tests.conftest import create_pdf


def _make_v32_config(tmp_path: Path) -> AppConfig:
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
        card=CardConfig(enabled=True, template_id="tpl_v32"),
        selection_timeout_sec=300,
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


def test_step2_printer1_office_shows_color_and_auto_duplex_labels(tmp_path: Path) -> None:
    """Printer 1 (color + auto duplex): both color buttons visible, duplex label is '自动双面' / '✓ 自动双面'."""
    cfg = _make_v32_config(tmp_path)
    cards = MockCardMessenger()
    service = PrintBotService(
        cfg,
        downloader=LocalFileDownloader(),
        backend=MockPrinterBackend(cfg.mock_prints_dir),
        card_messenger=cards,
    )
    pdf = create_pdf(tmp_path / "office.pdf", pages=3)
    out = service.handle_file_message(_make_msg(pdf, msg_id="v32_p1"))
    tid = out.card_out_track_id
    assert tid is not None

    # Step 1 -> select Printer 1
    cb = service.handle_card_callback(CardCallbackEvent("staff_alice", tid, "print_to:1"))
    assert cb.handled is True
    p = cards.cards_by_id[tid]["card_params"]
    assert p["status_text"] == "已选：办公室打印机\n当前选择：黑白 · 双面"
    assert p["options_text"] == ""
    assert p["btn_color_bw_visible"] == "true"
    assert p["btn_color_color_visible"] == "true"
    assert p["btn_color_bw_text"] == "✓ 黑白"
    assert p["btn_color_color_text"] == "彩色"
    assert p["btn_duplex_simplex_text"] == "单面"
    assert p["btn_duplex_duplex_text"] == "✓ 自动双面"

    # Toggle to simplex + color -> prefix updates accurately while keeping '自动双面'
    assert service.handle_card_callback(CardCallbackEvent("staff_alice", tid, "set_color:color")).handled is True
    assert service.handle_card_callback(CardCallbackEvent("staff_alice", tid, "set_duplex:simplex")).handled is True
    p2 = cards.cards_by_id[tid]["card_params"]
    assert p2["status_text"] == "已选：办公室打印机\n当前选择：彩色 · 单面"
    assert p2["options_text"] == ""
    assert p2["btn_color_bw_text"] == "黑白"
    assert p2["btn_color_color_text"] == "✓ 彩色"
    assert p2["btn_duplex_simplex_text"] == "✓ 单面"
    assert p2["btn_duplex_duplex_text"] == "自动双面"


@pytest.mark.parametrize(
    ("printer_id", "display_name"),
    [
        ("2", "中登打印机"),
        ("3", "碧桂园打印机"),
    ],
)
def test_step2_mono_manual_printers_hide_color_use_manual_duplex_label_and_reject_set_color(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    printer_id: str,
    display_name: str,
) -> None:
    """Printers 2 & 3 (mono + manual duplex): hide color button, label '手动双面'/'✓ 手动双面', reject set_color:color."""
    cfg = _make_v32_config(tmp_path)
    cards = MockCardMessenger()
    service = PrintBotService(
        cfg,
        downloader=LocalFileDownloader(),
        backend=MockPrinterBackend(cfg.mock_prints_dir),
        card_messenger=cards,
    )
    pdf = create_pdf(tmp_path / f"mono_{printer_id}.pdf", pages=4)
    out = service.handle_file_message(_make_msg(pdf, msg_id=f"v32_mono_{printer_id}"))
    tid = out.card_out_track_id
    assert tid is not None and out.job is not None

    # Select mono printer -> defaults bw + simplex
    cb_sel = service.handle_card_callback(
        CardCallbackEvent("staff_alice", tid, f"print_to:{printer_id}")
    )
    assert cb_sel.handled is True
    assert cb_sel.job.status == JobStatus.AWAITING_CONFIRM
    assert cb_sel.job.color_mode == "bw"
    assert cb_sel.job.duplex == "simplex"

    p = cards.cards_by_id[tid]["card_params"]
    assert p["status_text"] == f"已选：{display_name}\n当前选择：黑白 · 单面"
    assert p["options_text"] == ""
    assert p["btn_color_bw_visible"] == "true"
    assert p["btn_color_color_visible"] == "false"
    assert p["btn_color_bw_text"] == "✓ 黑白"
    assert p["btn_duplex_simplex_visible"] == "true"
    assert p["btn_duplex_duplex_visible"] == "true"
    assert p["btn_duplex_simplex_text"] == "✓ 单面"
    assert p["btn_duplex_duplex_text"] == "手动双面"

    # Toggle to duplex -> '✓ 手动双面', color button remains hidden, line 2 updates cleanly
    cb_dup = service.handle_card_callback(
        CardCallbackEvent("staff_alice", tid, "set_duplex:duplex")
    )
    assert cb_dup.handled is True
    p_dup = cards.cards_by_id[tid]["card_params"]
    assert p_dup["status_text"] == f"已选：{display_name}\n当前选择：黑白 · 双面"
    assert p_dup["options_text"] == ""
    assert p_dup["btn_duplex_simplex_text"] == "单面"
    assert p_dup["btn_duplex_duplex_text"] == "✓ 手动双面"
    assert p_dup["btn_color_color_visible"] == "false"

    # Defense: direct set_color:color callback is ignored and logged, job & card untouched
    updates_before = len(cards.updated_cards)
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="dingtalk_print_bot.service"):
        cb_bad_color = service.handle_card_callback(
            CardCallbackEvent("staff_alice", tid, "set_color:color")
        )
    assert cb_bad_color.handled is False
    assert cb_bad_color.reason == "color_not_supported"
    assert "忽略单色打印机的彩色切换回调" in caplog.text
    assert service.queue.get_by_id(out.job.id).color_mode == "bw"
    assert len(cards.updated_cards) == updates_before

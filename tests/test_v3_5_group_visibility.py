"""v3.5 unit & integration tests: 4 button-group visibility variables across all card stages.

All tests are 100% mocked (no real DingTalk, printer, or WPS calls).
"""

from __future__ import annotations

from pathlib import Path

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

GROUP_KEYS = (
    "grp_color_visible",
    "grp_duplex_visible",
    "grp_printers_visible",
    "grp_actions_visible",
)


def _extract_groups(params: dict[str, str]) -> dict[str, str]:
    for k in GROUP_KEYS:
        assert k in params, f"Missing group visibility key: {k}"
        assert params[k] in ("true", "false")
    return {k: params[k] for k in GROUP_KEYS}


def test_group_visibility_matrix_across_all_four_stages_including_mono_printer() -> None:
    """Direct builder checks for grp_*_visible across Step 1, Step 2 (color & mono), Flip, and Terminal."""
    printers = {
        "1": PrinterConfig("1", "Printer_Office", "办公室打印机", supports_color=True, duplex="auto", default_color="bw", default_duplex="duplex"),
        "2": PrinterConfig("2", "Printer_SiteA", "中登打印机", supports_color=False, duplex="manual", default_color="bw", default_duplex="simplex"),
        "3": PrinterConfig("3", "Printer_SiteB", "碧桂园打印机", supports_color=False, duplex="manual", default_color="bw", default_duplex="simplex"),
    }
    job = PrintJob(
        id=55,
        msg_id="m_grp",
        sender_staff_id="staff_alice",
        file_name="组显隐.pdf",
        file_ext=".pdf",
        file_size=2048,
        page_count=4,
        orientation="portrait",
        printer_id="2",
        printer_name="Printer_SiteA",
        status=JobStatus.AWAITING_CONFIRM,
        color_mode="bw",
        duplex="simplex",
    )

    # 1. Step 1 (AWAITING_SELECTION)
    s1 = build_selection_card_params(job, printers, timeout_sec=300)
    assert _extract_groups(s1) == {
        "grp_printers_visible": "true",
        "grp_actions_visible": "true",
        "grp_color_visible": "false",
        "grp_duplex_visible": "false",
    }
    # Existing per-button flags unchanged
    assert s1["btn1_visible"] == "true" and s1["btn_cancel_visible"] == "true"
    assert s1["btn_color_bw_visible"] == "false" and s1["btn_confirm_visible"] == "false"

    # 2a. Step 2 (AWAITING_CONFIRM) — Color printer (办公室)
    s2_color = build_confirm_card_params(job, printers, printers["1"])
    assert _extract_groups(s2_color) == {
        "grp_color_visible": "true",
        "grp_duplex_visible": "true",
        "grp_actions_visible": "true",
        "grp_printers_visible": "false",
    }
    assert s2_color["btn_color_bw_visible"] == "true"
    assert s2_color["btn_color_color_visible"] == "true"

    # 2b. Step 2 (AWAITING_CONFIRM) — Mono printers (中登 / 碧桂园): grp_color_visible MUST stay "true"
    for mono_pid in ("2", "3"):
        s2_mono = build_confirm_card_params(job, printers, printers[mono_pid])
        assert _extract_groups(s2_mono) == {
            "grp_color_visible": "true",
            "grp_duplex_visible": "true",
            "grp_actions_visible": "true",
            "grp_printers_visible": "false",
        }
        assert s2_mono["btn_color_bw_visible"] == "true"
        assert s2_mono["btn_color_color_visible"] == "false"

    # 3. AWAITING_FLIP
    s_flip = build_awaiting_flip_card_params(job, printers)
    assert _extract_groups(s_flip) == {
        "grp_actions_visible": "true",
        "grp_color_visible": "false",
        "grp_duplex_visible": "false",
        "grp_printers_visible": "false",
    }
    assert s_flip["btn_continue_visible"] == "true" and s_flip["btn_cancel_visible"] == "true"

    # 4. Terminal (all 4 groups false)
    for text in ("已取消打印", "已超时取消", "已完成（手动双面）", "手动双面超时，偶数页未打印"):
        s_term = build_terminal_card_params(job, printers, status_text=text)
        assert _extract_groups(s_term) == {
            "grp_color_visible": "false",
            "grp_duplex_visible": "false",
            "grp_printers_visible": "false",
            "grp_actions_visible": "false",
        }


def test_e2e_service_card_updates_always_include_all_four_group_flags(tmp_path: Path) -> None:
    """Every card sent or updated through PrintBotService carries all 4 grp_*_visible keys accurately."""
    cfg = AppConfig(
        backend="mock",
        work_dir=tmp_path / "work",
        printers={
            "1": PrinterConfig("1", "Printer_Office", "办公室打印机", supports_color=True, duplex="auto", default_color="bw", default_duplex="duplex"),
            "2": PrinterConfig("2", "Printer_SiteA", "中登打印机", driver="brlaser", supports_color=False, duplex="manual", default_color="bw", default_duplex="simplex"),
            "3": PrinterConfig("3", "Printer_SiteB", "碧桂园打印机", supports_color=False, duplex="manual", default_color="bw", default_duplex="simplex"),
        },
        default_printer="2",
        print_defaults=PrintOptions(),
        limits=LimitsConfig(),
        retention=RetentionConfig(),
        allowed_staff_ids=frozenset({"staff_alice"}),
        sumatra=SumatraConfig(),
        cups=CupsConfig(),
        card=CardConfig(enabled=True, template_id="tpl_v35"),
        selection_timeout_sec=300,
        credentials=DingTalkCredentials("cid", "csec", "rcode"),
    )
    cfg.ensure_directories()
    cards = MockCardMessenger()
    service = PrintBotService(
        cfg,
        downloader=LocalFileDownloader(),
        backend=MockPrinterBackend(cfg.mock_prints_dir),
        card_messenger=cards,
    )
    service.start_workers()
    try:
        pdf = create_pdf(tmp_path / "e2e_grp.pdf", pages=4)
        out = service.handle_file_message(
            IncomingFileMessage(
                msg_id="v35_e2e_1",
                sender_staff_id="staff_alice",
                sender_nick="Alice",
                conversation_type="1",
                msg_type="file",
                file_name=pdf.name,
                download_code=f"local://{pdf}",
                raw_local_path=pdf,
            )
        )
        tid = out.card_out_track_id
        assert tid is not None

        # Step 1
        assert _extract_groups(cards.cards_by_id[tid]["card_params"]) == {
            "grp_printers_visible": "true",
            "grp_actions_visible": "true",
            "grp_color_visible": "false",
            "grp_duplex_visible": "false",
        }
        # Step 2 (mono Printer 3)
        service.handle_card_callback(CardCallbackEvent("staff_alice", tid, "print_to:3"))
        assert _extract_groups(cards.cards_by_id[tid]["card_params"]) == {
            "grp_color_visible": "true",
            "grp_duplex_visible": "true",
            "grp_actions_visible": "true",
            "grp_printers_visible": "false",
        }
        # Manual duplex -> AWAITING_FLIP
        service.handle_card_callback(CardCallbackEvent("staff_alice", tid, "set_duplex:duplex"))
        service.handle_card_callback(CardCallbackEvent("staff_alice", tid, "confirm_print"))
        assert service.wait_for_idle(timeout=5.0)
        assert _extract_groups(cards.cards_by_id[tid]["card_params"]) == {
            "grp_actions_visible": "true",
            "grp_color_visible": "false",
            "grp_duplex_visible": "false",
            "grp_printers_visible": "false",
        }
        # Continue -> DONE (terminal: all 4 false)
        service.handle_card_callback(CardCallbackEvent("staff_alice", tid, "manual_duplex_continue"))
        assert service.wait_for_idle(timeout=5.0)
        assert _extract_groups(cards.cards_by_id[tid]["card_params"]) == {
            "grp_color_visible": "false",
            "grp_duplex_visible": "false",
            "grp_printers_visible": "false",
            "grp_actions_visible": "false",
        }

        # Every single sent/updated card payload in the entire run had all 4 keys
        for record in cards.sent_cards + cards.updated_cards:
            _extract_groups(record["card_params"])
    finally:
        service.stop_workers()

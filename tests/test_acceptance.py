"""End-to-end acceptance tests covering all 8 TASK.md MVP criteria."""

from __future__ import annotations

import json
import subprocess
import sys
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app.config import AppConfig, LimitsConfig
from app.downloader import LocalFileDownloader
from app.models import IncomingFileMessage, JobStatus
from app.print_backends import MockPrinterBackend
from app.queue import JobQueue
from app.service import PrintBotService
from tests.conftest import create_image, create_pdf


def _make_msg(
    local_path: Path,
    *,
    msg_id: str,
    sender: str = "staff_owner_001",
    chat_type: str = "1",
    file_size_hint: int | None = None,
) -> IncomingFileMessage:
    return IncomingFileMessage(
        msg_id=msg_id,
        sender_staff_id=sender,
        sender_nick="测试用户",
        conversation_type=chat_type,
        msg_type="file",
        file_name=local_path.name,
        download_code=f"local://{local_path}",
        file_size_hint=file_size_hint,
        raw_local_path=local_path,
    )


def test_acceptance_1_pdf_full_flow_mock_record_and_receipt_discipline(
    app_config: AppConfig, tmp_path: Path
) -> None:
    """① PDF 走完全流程且 mock 记录正确；两段式回执符合措辞纪律（绝不写打印成功）。"""
    pdf_path = create_pdf(tmp_path / "报价单.pdf", pages=3)
    backend = MockPrinterBackend(app_config.mock_prints_dir)
    service = PrintBotService(
        app_config,
        downloader=LocalFileDownloader(),
        backend=backend,
    )

    replies: list[str] = []
    outcome = service.handle_file_message(
        _make_msg(pdf_path, msg_id="msg_acc_1"),
        reply_cb=replies.append,
    )

    assert outcome.accepted is True
    assert outcome.duplicate is False
    assert outcome.job is not None
    assert outcome.job.status == JobStatus.DONE
    assert outcome.job.page_count == 3
    assert outcome.job.orientation == "portrait"

    # Verify two-stage receipts & strict wording discipline
    assert len(replies) == 2
    assert replies[0] == "已收到《报价单.pdf》，共 3 页，打印中"
    assert "已提交到 1 号机打印队列" in replies[1]
    for reply in replies:
        assert "打印成功" not in reply

    # Verify mock backend JSON record
    assert outcome.print_result is not None
    assert outcome.print_result.record_path is not None
    record = json.loads(Path(outcome.print_result.record_path).read_text(encoding="utf-8"))
    assert record["printer_id"] == "1"
    assert record["printer_name"] == "HP LaserJet Pro M428"
    assert record["page_count"] == 3
    assert record["orientation"] == "portrait"
    assert record["options"]["paper"] == "A4"
    assert record["options"]["copies"] == 1
    assert record["options"]["duplex"] is False
    assert record["options"]["auto_rotate"] is True
    assert record["options"]["fit"] is True

    # Verify audit log contains metadata only
    audit_lines = (app_config.logs_dir / "audit.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(audit_lines) == 1
    audit_entry = json.loads(audit_lines[0])
    assert audit_entry["file_name"] == "报价单.pdf"
    assert audit_entry["page_count"] == 3
    assert audit_entry["sender_staff_id"] == "staff_owner_001"
    assert audit_entry["result"] == "submitted_to_queue"


def test_acceptance_2_landscape_pdf_pages_and_orientation(
    app_config: AppConfig, tmp_path: Path
) -> None:
    """② 横版 PDF 页数与方向处理正确。"""
    pdf_path = create_pdf(
        tmp_path / "横向财务报表.pdf",
        pages=5,
        width=841.89,
        height=595.28,
    )
    backend = MockPrinterBackend(app_config.mock_prints_dir)
    service = PrintBotService(
        app_config,
        downloader=LocalFileDownloader(),
        backend=backend,
    )

    outcome = service.handle_file_message(_make_msg(pdf_path, msg_id="msg_acc_2"))
    assert outcome.job is not None
    assert outcome.job.status == JobStatus.DONE
    assert outcome.job.page_count == 5
    assert outcome.job.orientation == "landscape"
    assert outcome.replies[0] == "已收到《横向财务报表.pdf》，共 5 页，打印中"
    assert "已提交到 1 号机打印队列" in outcome.replies[1]
    assert backend.calls[0]["orientation"] == "landscape"
    assert backend.calls[0]["page_count"] == 5


def test_acceptance_3_jpg_converts_to_a4_pdf_and_completes(
    app_config: AppConfig, tmp_path: Path
) -> None:
    """③ JPG 图片生成 A4 PDF 并走完流程。"""
    jpg_path = create_image(
        tmp_path / "发票照片.jpg",
        size=(1600, 1200),
        img_format="JPEG",
    )
    backend = MockPrinterBackend(app_config.mock_prints_dir)
    service = PrintBotService(
        app_config,
        downloader=LocalFileDownloader(),
        backend=backend,
    )

    outcome = service.handle_file_message(_make_msg(jpg_path, msg_id="msg_acc_3"))
    assert outcome.job is not None
    assert outcome.job.status == JobStatus.DONE
    assert outcome.job.page_count == 1
    assert outcome.job.converted_path is not None
    assert outcome.job.converted_path.endswith("_a4.pdf")
    assert Path(outcome.job.converted_path).is_file()
    assert outcome.replies[0] == "已收到《发票照片.jpg》，共 1 页，打印中"
    assert "已提交到 1 号机打印队列" in outcome.replies[1]
    assert len(backend.calls) == 1
    assert backend.calls[0]["orientation"] == "landscape"


def test_acceptance_4_duplicate_msg_id_creates_only_one_job(
    app_config: AppConfig, tmp_path: Path
) -> None:
    """④ 同一 msgId 投递两次只产生一个打印任务。"""
    pdf_path = create_pdf(tmp_path / "合同.pdf", pages=2)
    backend = MockPrinterBackend(app_config.mock_prints_dir)
    service = PrintBotService(
        app_config,
        downloader=LocalFileDownloader(),
        backend=backend,
    )

    msg = _make_msg(pdf_path, msg_id="msg_dup_same_001")
    first = service.handle_file_message(msg)
    second = service.handle_file_message(msg)

    assert first.accepted is True
    assert first.duplicate is False
    assert second.accepted is True
    assert second.duplicate is True
    assert first.job is not None and second.job is not None
    assert first.job.id == second.job.id
    # Printer must only be called once
    assert len(backend.calls) == 1
    assert len(service.queue.list_jobs()) == 1


def test_acceptance_5_non_whitelisted_sender_rejected_with_alert(
    app_config: AppConfig, tmp_path: Path
) -> None:
    """⑤ 非白名单发送人被拒并回告警文本。"""
    pdf_path = create_pdf(tmp_path / "secret.pdf", pages=1)
    backend = MockPrinterBackend(app_config.mock_prints_dir)
    service = PrintBotService(
        app_config,
        downloader=LocalFileDownloader(),
        backend=backend,
    )

    outcome = service.handle_file_message(
        _make_msg(pdf_path, msg_id="msg_unauth_1", sender="stranger_999")
    )
    assert outcome.accepted is False
    assert outcome.job is None
    assert len(backend.calls) == 0
    assert len(service.queue.list_jobs()) == 0
    assert len(outcome.replies) == 1
    assert "白名单" in outcome.replies[0] or "权限告警" in outcome.replies[0]


def test_group_chat_message_rejected(app_config: AppConfig, tmp_path: Path) -> None:
    """群聊消息必须拒收（MVP 仅做单聊）。"""
    pdf_path = create_pdf(tmp_path / "group.pdf", pages=1)
    backend = MockPrinterBackend(app_config.mock_prints_dir)
    service = PrintBotService(
        app_config,
        downloader=LocalFileDownloader(),
        backend=backend,
    )

    outcome = service.handle_file_message(
        _make_msg(pdf_path, msg_id="msg_grp_1", chat_type="2")
    )
    assert outcome.accepted is False
    assert len(backend.calls) == 0
    assert "单聊" in outcome.replies[0]


def test_acceptance_6_unsupported_type_and_oversized_rejected(
    app_config: AppConfig, tmp_path: Path
) -> None:
    """⑥ 不支持的类型（如 .zip）和超限文件被拒并回明确原因。"""
    small_limit_cfg = replace(
        app_config,
        limits=LimitsConfig(
            max_file_size_mb=1,
            allowed_extensions=(".pdf", ".jpg", ".jpeg", ".png"),
        ),
    )
    backend = MockPrinterBackend(small_limit_cfg.mock_prints_dir)
    service = PrintBotService(
        small_limit_cfg,
        downloader=LocalFileDownloader(),
        backend=backend,
    )

    # 6a: .zip rejected with explicit reason
    zip_path = tmp_path / "bundle.zip"
    zip_path.write_bytes(b"PK\x03\x04dummyzip")
    zip_outcome = service.handle_file_message(_make_msg(zip_path, msg_id="msg_zip_1"))
    assert zip_outcome.accepted is False
    assert len(backend.calls) == 0
    assert ".zip" in zip_outcome.replies[0]
    assert "不支持" in zip_outcome.replies[0]

    # 6b: Oversized PDF (>1MB in this config) rejected with explicit reason
    huge_pdf = tmp_path / "oversized.pdf"
    huge_pdf.write_bytes(b"%PDF-1.4\n" + b"A" * (1024 * 1024 + 512))
    big_outcome = service.handle_file_message(_make_msg(huge_pdf, msg_id="msg_big_1"))
    assert big_outcome.accepted is False
    assert len(backend.calls) == 0
    assert "超过上限" in big_outcome.replies[0]


def test_acceptance_7_backend_error_failed_and_retention_policies(
    app_config: AppConfig, tmp_path: Path
) -> None:
    """⑦ 打印后端抛错时任务落 failed 且回执说明失败、原件按 24 小时策略保留；成功件 10 分钟删除。"""
    # Part A: Failing print job -> status=failed, failure receipt, 24h retention
    fail_pdf = create_pdf(tmp_path / "fail_doc.pdf", pages=2)
    failing_backend = MockPrinterBackend(
        app_config.mock_prints_dir,
        fail_with="模拟打印队列脱机",
    )
    fail_service = PrintBotService(
        app_config,
        downloader=LocalFileDownloader(),
        backend=failing_backend,
    )
    fail_outcome = fail_service.handle_file_message(
        _make_msg(fail_pdf, msg_id="msg_fail_1")
    )
    assert fail_outcome.job is not None
    assert fail_outcome.job.status == JobStatus.FAILED
    assert "模拟打印队列脱机" in (fail_outcome.job.error_message or "")
    assert len(fail_outcome.replies) == 2
    assert "失败" in fail_outcome.replies[1]
    assert "24 小时" in fail_outcome.replies[1]
    assert fail_outcome.job.source_path is not None
    fail_source = Path(fail_outcome.job.source_path)
    assert fail_source.is_file()

    # Part B: Successful print job -> 10m retention
    ok_pdf = create_pdf(tmp_path / "ok_doc.pdf", pages=1)
    ok_service = PrintBotService(
        app_config,
        downloader=LocalFileDownloader(),
        backend=MockPrinterBackend(app_config.mock_prints_dir),
    )
    ok_outcome = ok_service.handle_file_message(_make_msg(ok_pdf, msg_id="msg_ok_1"))
    assert ok_outcome.job is not None
    assert ok_outcome.job.status == JobStatus.DONE
    ok_source = Path(ok_outcome.job.source_path)
    assert ok_source.is_file()

    now = datetime.now(timezone.utc)

    # After 11 minutes: successful job deleted, failed job MUST STILL EXIST
    cleaned_11m = ok_service.run_cleanup(now=now + timedelta(minutes=11))
    assert cleaned_11m == 1
    assert not ok_source.exists()
    assert fail_source.is_file()

    # After 23 hours: failed job STILL EXISTS
    cleaned_23h = ok_service.run_cleanup(now=now + timedelta(hours=23))
    assert cleaned_23h == 0
    assert fail_source.is_file()

    # After 24h + 1m: failed job now deleted
    cleaned_25h = ok_service.run_cleanup(now=now + timedelta(hours=24, minutes=1))
    assert cleaned_25h == 1
    assert not fail_source.exists()


def test_acceptance_8_restart_recovery_of_unfinished_jobs(
    app_config: AppConfig, tmp_path: Path
) -> None:
    """⑧ 服务重启后队列里未完成任务可恢复/可查。"""
    # Simulate a crash after downloading a JPG (stuck in DOWNLOADED state)
    jpg_origin = create_image(tmp_path / "interrupted.jpg", size=(800, 1000), img_format="JPEG")
    queue_before = JobQueue(app_config.db_path, work_dir=app_config.work_dir)
    job, created = queue_before.create_if_absent(
        msg_id="msg_restart_001",
        sender_staff_id="staff_owner_001",
        file_name="interrupted.jpg",
        file_ext=".jpg",
        printer_id="1",
        printer_name="HP LaserJet Pro M428",
        download_code=f"local://{jpg_origin}",
    )
    assert created is True
    assert job.id is not None

    dl_dir = app_config.downloads_dir / f"job_{job.id}"
    dl_dir.mkdir(parents=True, exist_ok=True)
    saved_source = dl_dir / "interrupted.jpg"
    saved_source.write_bytes(jpg_origin.read_bytes())
    queue_before.mark_downloaded(
        job.id,
        source_path=saved_source,
        file_size=saved_source.stat().st_size,
    )

    # Simulate fresh process restart: brand-new PrintBotService reading same SQLite DB
    fresh_backend = MockPrinterBackend(app_config.mock_prints_dir)
    restarted_service = PrintBotService(
        app_config,
        downloader=LocalFileDownloader(),
        backend=fresh_backend,
    )

    # 1. Unfinished job is queryable immediately after restart
    unfinished = restarted_service.queue.list_unfinished_jobs()
    assert len(unfinished) == 1
    assert unfinished[0].msg_id == "msg_restart_001"
    assert unfinished[0].status == JobStatus.DOWNLOADED

    # 2. Running startup recovery finishes conversion and printing
    recovered_outcomes = restarted_service.recover_unfinished_jobs()
    assert len(recovered_outcomes) == 1
    assert recovered_outcomes[0].job is not None
    assert recovered_outcomes[0].job.status == JobStatus.DONE
    assert len(fresh_backend.calls) == 1
    assert restarted_service.queue.list_unfinished_jobs() == []


def test_simulate_cli_end_to_end(tmp_path: Path) -> None:
    """验证 `python -m app.simulate <本地文件路径>` 模拟模式命令行入口可完整运行。"""
    cfg_path = tmp_path / "sim_config.yaml"
    cfg_path.write_text(
        f"""
backend: mock
work_dir: {tmp_path / 'work'}
printers:
  "1": "Sim-Printer-1"
default_printer: "1"
print_defaults:
  paper: "A4"
  copies: 1
  duplex: false
  auto_rotate: true
  fit: true
limits:
  max_file_size_mb: 50
  allowed_extensions: [".pdf", ".jpg", ".jpeg", ".png"]
security:
  allowed_staff_ids: ["staff_owner_001"]
""",
        encoding="utf-8",
    )
    sample_pdf = create_pdf(tmp_path / "cli_test.pdf", pages=2)

    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "app.simulate",
            str(sample_pdf),
            "--config",
            str(cfg_path),
            "--msg-id",
            "cli_msg_001",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "已收到《cli_test.pdf》，共 2 页，打印中" in proc.stdout
    assert "已提交到 1 号机打印队列" in proc.stdout
    assert "打印成功" not in proc.stdout

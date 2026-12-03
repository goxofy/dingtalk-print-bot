"""Unit tests for Sumatra/CUPS backends, DingTalk downloader, and Stream payload parser."""

from __future__ import annotations

import subprocess
from pathlib import Path

import httpx
import pytest

from app.bot import parse_stream_payload
from app.config import DingTalkCredentials
from app.downloader import DingTalkFileDownloader, FileTooLargeError
from app.models import IncomingFileMessage, PrinterConfig, PrintOptions
from app.print_backends import (
    CupsPrinterBackend,
    PrintBackendError,
    SumatraPrinterBackend,
)
from tests.conftest import create_pdf


def test_sumatra_command_construction_and_execution(tmp_path: Path) -> None:
    pdf_path = create_pdf(tmp_path / "doc.pdf", pages=1)
    captured: list[list[str]] = []

    def fake_runner(cmd, **kwargs):
        captured.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    backend = SumatraPrinterBackend(
        executable_path="C:\\Tools\\SumatraPDF.exe",
        timeout_seconds=30,
        runner=fake_runner,
    )
    printer = PrinterConfig(printer_id="1", system_name="HP LaserJet Pro M428")
    options = PrintOptions(paper="A4", copies=1, duplex=False, auto_rotate=True, fit=True)

    result = backend.print_pdf(pdf_path, printer, options)
    assert result.backend == "sumatra"
    assert len(captured) == 1
    assert captured[0] == [
        "C:\\Tools\\SumatraPDF.exe",
        "-print-to",
        "HP LaserJet Pro M428",
        "-silent",
        "-print-settings",
        "fit,paper=A4,simplex,1x",
        str(pdf_path),
    ]


def test_sumatra_nonzero_exit_raises_backend_error(tmp_path: Path) -> None:
    pdf_path = create_pdf(tmp_path / "doc.pdf", pages=1)

    def fail_runner(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="Printer not found")

    backend = SumatraPrinterBackend("SumatraPDF.exe", runner=fail_runner)
    with pytest.raises(PrintBackendError, match="Printer not found"):
        backend.print_pdf(
            pdf_path,
            PrinterConfig("1", "MissingPrinter"),
            PrintOptions(),
        )


def test_cups_command_construction_and_job_id_parsing(tmp_path: Path) -> None:
    pdf_path = create_pdf(tmp_path / "doc.pdf", pages=1)
    captured: list[list[str]] = []

    def fake_runner(cmd, **kwargs):
        captured.append(cmd)
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout="request id is Office_Printer-42 (1 file(s))\n",
            stderr="",
        )

    backend = CupsPrinterBackend(lp_command="lp", runner=fake_runner)
    result = backend.print_pdf(
        pdf_path,
        PrinterConfig("1", "Office_Printer"),
        PrintOptions(paper="A4", copies=1, duplex=False, auto_rotate=True, fit=True),
    )
    assert result.backend == "cups"
    assert result.external_job_id == "Office_Printer-42"
    assert captured[0] == [
        "lp",
        "-d",
        "Office_Printer",
        "-n",
        "1",
        "-o",
        "media=A4",
        "-o",
        "sides=one-sided",
        "-o",
        "fit-to-page",
        str(pdf_path),
    ]


def test_cups_brlaser_driver_renders_pjl_and_submits_raw(tmp_path: Path) -> None:
    pdf_path = create_pdf(tmp_path / "doc.pdf", pages=1)
    fake_cg = tmp_path / "cgpdftoraster"
    fake_br = tmp_path / "rastertobrlaser"
    fake_ppd = tmp_path / "br1600.ppd"
    fake_cg.write_text("#!/bin/sh\n", encoding="utf-8")
    fake_br.write_text("#!/bin/sh\n", encoding="utf-8")
    fake_ppd.write_text("*PPD-Adobe: \"4.3\"\n", encoding="utf-8")

    calls: list[tuple[list[str], dict]] = []
    submitted_prn_paths: list[Path] = []

    def fake_runner(cmd, **kwargs):
        calls.append((cmd, kwargs))
        if cmd[0] == str(fake_cg):
            assert kwargs["env"]["PPD"] == str(fake_ppd)
            return subprocess.CompletedProcess(cmd, 0, stdout=b"RASTER_BYTES", stderr=b"")
        if cmd[0] == str(fake_br):
            assert kwargs["input"] == b"RASTER_BYTES"
            assert kwargs["env"]["PPD"] == str(fake_ppd)
            return subprocess.CompletedProcess(
                cmd, 0, stdout=b"\x1b%-12345X@PJL\n@PJL JOB NAME=\"1\"\nDATA\x1b%-12345X\n", stderr=b""
            )
        if cmd[0] == "lp":
            prn = Path(cmd[-1])
            submitted_prn_paths.append(prn)
            assert prn.is_file()
            assert b"@PJL JOB NAME=" in prn.read_bytes()
            return subprocess.CompletedProcess(
                cmd, 0, stdout="请求id是Printer_SiteA-14（1个文件）\n", stderr=""
            )
        raise AssertionError(f"Unexpected command: {cmd}")

    backend = CupsPrinterBackend(
        lp_command="lp",
        brlaser_filter_path=str(fake_br),
        brlaser_ppd_path=str(fake_ppd),
        cgpdftoraster_path=str(fake_cg),
        runner=fake_runner,
    )
    printer = PrinterConfig(
        printer_id="2",
        system_name="Printer_SiteA",
        display_name="中登打印机",
        driver="brlaser",
    )
    result = backend.print_pdf(pdf_path, printer, PrintOptions())
    assert result.backend == "cups+brlaser"
    assert result.external_job_id == "Printer_SiteA-14"
    assert len(calls) == 3
    assert calls[2][0][:5] == ["lp", "-d", "Printer_SiteA", "-o", "raw"]
    # Temporary .prn file must be cleaned up after lp submission
    assert len(submitted_prn_paths) == 1
    assert not submitted_prn_paths[0].exists()


def test_cups_brlaser_missing_filter_raises_backend_error(tmp_path: Path) -> None:
    pdf_path = create_pdf(tmp_path / "doc.pdf", pages=1)
    backend = CupsPrinterBackend(
        lp_command="lp",
        brlaser_filter_path=str(tmp_path / "nonexistent_rastertobrlaser"),
        brlaser_ppd_path=str(tmp_path / "br1600.ppd"),
    )
    printer = PrinterConfig("2", "Printer_SiteA", "中登打印机", driver="brlaser")
    with pytest.raises(PrintBackendError, match="brlaser"):
        backend.print_pdf(pdf_path, printer, PrintOptions())


def test_dingtalk_downloader_exchanges_code_and_streams_file(tmp_path: Path) -> None:
    sample_pdf = create_pdf(tmp_path / "origin.pdf", pages=2).read_bytes()
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(f"{request.method} {request.url.path}")
        if request.url.path == "/v1.0/oauth2/accessToken":
            return httpx.Response(200, json={"accessToken": "tok_abc", "expireIn": 7200})
        if request.url.path == "/v1.0/robot/messageFiles/download":
            assert request.headers["x-acs-dingtalk-access-token"] == "tok_abc"
            return httpx.Response(
                200,
                json={"downloadUrl": "https://files.example.com/temp/report.pdf"},
            )
        if request.url.host == "files.example.com":
            return httpx.Response(
                200,
                content=sample_pdf,
                headers={"Content-Length": str(len(sample_pdf))},
            )
        return httpx.Response(404)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    downloader = DingTalkFileDownloader(
        DingTalkCredentials(
            client_id="cid_1",
            client_secret="csec_1",
            robot_code="rcode_1",
        ),
        http_client=client,
    )
    msg = IncomingFileMessage(
        msg_id="m_dl_1",
        sender_staff_id="staff_owner_001",
        sender_nick="Owner",
        conversation_type="1",
        msg_type="file",
        file_name="report.pdf",
        download_code="dl_code_123",
    )

    result = downloader.download(
        msg,
        job_id=10,
        dest_dir=tmp_path / "downloads",
        max_bytes=50 * 1024 * 1024,
    )
    assert result.local_path.is_file()
    assert result.file_size == len(sample_pdf)
    assert calls == [
        "POST /v1.0/oauth2/accessToken",
        "POST /v1.0/robot/messageFiles/download",
        "GET /temp/report.pdf",
    ]


def test_dingtalk_downloader_blocks_oversized_stream(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1.0/oauth2/accessToken":
            return httpx.Response(200, json={"accessToken": "tok_abc", "expireIn": 7200})
        if request.url.path == "/v1.0/robot/messageFiles/download":
            return httpx.Response(
                200,
                json={"downloadUrl": "https://files.example.com/temp/huge.pdf"},
            )
        return httpx.Response(200, content=b"%PDF-1.4\n" + b"X" * 2048)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    downloader = DingTalkFileDownloader(
        DingTalkCredentials("cid", "csec", "rcode"),
        http_client=client,
    )
    msg = IncomingFileMessage(
        msg_id="m_big",
        sender_staff_id="staff_owner_001",
        sender_nick="Owner",
        conversation_type="1",
        msg_type="file",
        file_name="huge.pdf",
        download_code="dl_big",
    )

    with pytest.raises(FileTooLargeError):
        downloader.download(
            msg,
            job_id=11,
            dest_dir=tmp_path / "downloads",
            max_bytes=1024,
        )


def test_parse_stream_payload_file_and_picture() -> None:
    file_payload = {
        "msgId": "msg_file_001",
        "msgtype": "file",
        "conversationType": "1",
        "senderStaffId": "staff_owner_001",
        "senderNick": "张三",
        "content": {
            "downloadCode": "code_file_xyz",
            "fileName": "合同.pdf",
        },
    }
    parsed_file = parse_stream_payload(file_payload)
    assert parsed_file is not None
    assert parsed_file.msg_id == "msg_file_001"
    assert parsed_file.file_name == "合同.pdf"
    assert parsed_file.download_code == "code_file_xyz"
    assert parsed_file.conversation_type == "1"

    pic_payload = {
        "msgId": "msg_pic_002",
        "msgtype": "picture",
        "conversationType": "1",
        "senderStaffId": "staff_owner_001",
        "senderNick": "张三",
        "content": {
            "downloadCode": "code_pic_xyz",
        },
    }
    parsed_pic = parse_stream_payload(pic_payload)
    assert parsed_pic is not None
    assert parsed_pic.msg_type == "picture"
    assert parsed_pic.download_code == "code_pic_xyz"
    assert parsed_pic.file_name.startswith("image_")

    # Text message returns None (not a file/picture print job)
    text_payload = {
        "msgId": "msg_txt_003",
        "msgtype": "text",
        "conversationType": "1",
        "senderStaffId": "staff_owner_001",
        "text": {"content": "你好"},
    }
    assert parse_stream_payload(text_payload) is None

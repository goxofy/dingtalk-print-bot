"""Unit and end-to-end tests for WPS remote Office-to-PDF conversion.

All HTTP interactions are intercepted via httpx.MockTransport; tests NEVER access
the real intranet WPS service.
"""

from __future__ import annotations

import hashlib
import json
import logging
import zipfile
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

import httpx
import pytest

from app import simulate
from app.config import (
    DEFAULT_OFFICE_EXTENSIONS,
    AppConfig,
    LimitsConfig,
    WpsRemoteConfig,
    load_config,
)
from app.downloader import LocalFileDownloader
from app.models import IncomingFileMessage, JobStatus, PageOrientation, PrintOptions
from app.pipeline import DocumentPipeline, PipelineError, WpsConversionError
from app.print_backends import MockPrinterBackend
from app.service import PrintBotService
from app.wps_converter import WpsRemoteConverter, mask_download_token
from tests.conftest import create_pdf

FAKE_BASE_URL = "https://wps-mock.example.invalid:9003"


def _create_fake_docx(path: Path) -> Path:
    """Create a minimal ZIP-container .docx file (starts with PK\\x03\\x04)."""
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("word/document.xml", "<w:document>hello</w:document>")
    return path


def _make_wps_config(**overrides) -> WpsRemoteConfig:
    defaults = {
        "enabled": True,
        "base_url": FAKE_BASE_URL,
        "upload_path": "/web-preview/api/upload",
        "convert_path": "/web-preview/api/convert",
        "download_path": "/web-preview/api/download/{download}",
        "timeout_sec": 120,
        "verify_tls": True,
        "file_field": "file",
        "target_format": "pdf",
    }
    defaults.update(overrides)
    return WpsRemoteConfig(**defaults)


def test_wps_config_loading_defaults_and_timeout_clamping(tmp_path: Path) -> None:
    cfg_file = tmp_path / "wps_cfg.yaml"
    cfg_file.write_text(
        """
backend: mock
printers:
  "1": "P1"
default_printer: "1"
wps_remote:
  enabled: true
  base_url: "https://wps-mock.example.invalid:9003/"
  timeout_sec: 999
  verify_tls: false
  file_field: "upload_file"
  target_format: "pdf"
""",
        encoding="utf-8",
    )
    cfg = load_config(config_path=cfg_file, env={})
    assert cfg.wps_remote.enabled is True
    assert cfg.wps_remote.base_url == FAKE_BASE_URL
    assert cfg.wps_remote.upload_path == "/web-preview/api/upload"
    assert cfg.wps_remote.convert_path == "/web-preview/api/convert"
    assert cfg.wps_remote.download_path == "/web-preview/api/download/{download}"
    assert cfg.wps_remote.timeout_sec == 600  # clamped to max 600
    assert cfg.wps_remote.verify_tls is False
    assert cfg.wps_remote.file_field == "upload_file"
    assert cfg.wps_remote.target_format == "pdf"

    # Clamping lower bound & invalid fallback
    assert WpsRemoteConfig(timeout_sec=1).timeout_sec == 5
    assert WpsRemoteConfig(timeout_sec="bad").timeout_sec == 120  # type: ignore[arg-type]


def test_wps_converter_supported_extensions() -> None:
    expected = {
        ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
        ".wps", ".et", ".dps", ".rtf", ".odt", ".ods", ".odp",
    }
    assert set(WpsRemoteConverter.supported_extensions) == expected
    assert set(DEFAULT_OFFICE_EXTENSIONS) == expected


def test_wps_three_step_success_headers_md5_and_wps_date(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    docx = _create_fake_docx(tmp_path / "季度总结.docx")
    pdf_bytes = create_pdf(tmp_path / "server_out.pdf", pages=3).read_bytes()
    secret_token = "tok_1234567890_secret_xyz9"
    recorded: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        recorded.append(request)
        # Common headers verified on all 3 requests
        assert request.headers["user-agent"] == "dingtalk-print-bot/1.0"
        assert request.headers["origin"] == FAKE_BASE_URL
        assert request.headers["referer"] == f"{FAKE_BASE_URL}/web/feature"

        if request.url.path == "/web-preview/api/upload":
            assert request.method == "POST"
            assert "multipart/form-data; boundary=" in request.headers["content-type"]
            assert b'name="file"; filename="' in request.content
            return httpx.Response(200, json={"code": 200, "data": {"id": "up_001"}})

        if request.url.path == "/web-preview/api/convert":
            assert request.method == "POST"
            assert request.headers["content-type"] == "application/json"
            raw_body = request.content
            # Must be compact UTF-8 JSON matching exact Content-Md5 lowercase hex
            assert raw_body == b'{"id":"up_001","targetFileFormat":"pdf"}'
            expected_md5 = hashlib.md5(raw_body).hexdigest()
            assert request.headers["content-md5"] == expected_md5
            assert len(request.headers["content-md5"]) == 32
            assert request.headers["content-md5"] == request.headers["content-md5"].lower()
            # WPS-Date must be present and valid GMT RFC-2822 timestamp
            wps_date = request.headers.get("wps-date")
            assert wps_date and wps_date.endswith("GMT")
            parsed_dt = parsedate_to_datetime(wps_date)
            assert parsed_dt.tzinfo is not None
            return httpx.Response(
                200, json={"code": 0, "data": {"download": secret_token}}
            )

        if request.url.path == f"/web-preview/api/download/{secret_token}":
            assert request.method == "GET"
            assert "content-md5" not in request.headers
            assert "wps-date" not in request.headers
            return httpx.Response(
                200,
                content=pdf_bytes,
                headers={"Content-Type": "application/pdf"},
            )

        return httpx.Response(404)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    converter = WpsRemoteConverter(_make_wps_config(), http_client=client)

    with caplog.at_level(logging.INFO, logger="dingtalk_print_bot.wps_converter"):
        result = converter.process(
            docx,
            output_dir=tmp_path / "converted",
            options=PrintOptions(),
            job_id=7,
        )

    assert len(recorded) == 3
    assert result.pdf_path.is_file()
    assert result.page_count == 3
    assert result.orientation == PageOrientation.PORTRAIT
    assert result.converted_from_image is False
    assert result.detected_ext == ".docx"

    # Full token must NEVER appear in logs; only masked first-4/last-4 allowed
    assert secret_token not in caplog.text
    assert mask_download_token(secret_token) in caplog.text


def test_wps_download_follows_json_secondary_url(tmp_path: Path) -> None:
    xlsx = _create_fake_docx(tmp_path / "预算表.xlsx")
    pdf_bytes = create_pdf(
        tmp_path / "sheet.pdf", pages=2, width=841.89, height=595.28
    ).read_bytes()
    paths_hit: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths_hit.append(request.url.path)
        if request.url.path == "/web-preview/api/upload":
            return httpx.Response(200, json={"code": "SUCCESS", "data": {"id": "up_2"}})
        if request.url.path == "/web-preview/api/convert":
            return httpx.Response(
                200, json={"success": True, "data": {"download": "dl_tok_nested_001"}}
            )
        if request.url.path == "/web-preview/api/download/dl_tok_nested_001":
            return httpx.Response(
                200,
                json={"data": {"downloadUrl": "/files/final_result.pdf"}},
                headers={"Content-Type": "application/json"},
            )
        if request.url.path == "/files/final_result.pdf":
            return httpx.Response(
                200,
                content=pdf_bytes,
                headers={"Content-Type": "application/pdf"},
            )
        return httpx.Response(404)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    converter = WpsRemoteConverter(_make_wps_config(), http_client=client)
    result = converter.process(
        xlsx,
        output_dir=tmp_path / "converted",
        options=PrintOptions(),
        job_id=8,
    )

    assert paths_hit == [
        "/web-preview/api/upload",
        "/web-preview/api/convert",
        "/web-preview/api/download/dl_tok_nested_001",
        "/files/final_result.pdf",
    ]
    assert result.page_count == 2
    assert result.orientation == PageOrientation.LANDSCAPE


@pytest.mark.parametrize(
    "payload",
    [
        {"code": 500, "msg": "服务繁忙"},
        {"code": "ERROR", "message": "不支持的文档密码保护"},
        {"success": False, "msg": "转换队列已满"},
    ],
)
def test_wps_business_error_code_raises_pipeline_error(
    tmp_path: Path, payload: dict
) -> None:
    docx = _create_fake_docx(tmp_path / "err.docx")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/web-preview/api/upload":
            return httpx.Response(200, json={"code": 200, "data": {"id": "up_err"}})
        return httpx.Response(200, json=payload)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    converter = WpsRemoteConverter(_make_wps_config(), http_client=client)

    with pytest.raises(WpsConversionError) as exc_info:
        converter.process(docx, tmp_path / "converted", PrintOptions(), job_id=9)
    assert isinstance(exc_info.value, PipelineError)


def test_wps_missing_upload_id_or_download_token_raises(tmp_path: Path) -> None:
    docx = _create_fake_docx(tmp_path / "missing.docx")

    # Case 1: upload missing data.id
    client1 = httpx.Client(
        transport=httpx.MockTransport(
            lambda req: httpx.Response(200, json={"code": 200, "data": {}})
        )
    )
    conv1 = WpsRemoteConverter(_make_wps_config(), http_client=client1)
    with pytest.raises(WpsConversionError, match="data.id"):
        conv1.process(docx, tmp_path / "converted", PrintOptions(), job_id=10)

    # Case 2: convert missing data.download
    def handler2(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/web-preview/api/upload":
            return httpx.Response(200, json={"code": 200, "data": {"id": "up_ok"}})
        return httpx.Response(200, json={"code": 200, "data": {"download": ""}})

    client2 = httpx.Client(transport=httpx.MockTransport(handler2))
    conv2 = WpsRemoteConverter(_make_wps_config(), http_client=client2)
    with pytest.raises(WpsConversionError, match="data.download"):
        conv2.process(docx, tmp_path / "converted", PrintOptions(), job_id=11)


def test_wps_non_pdf_download_rejected_and_token_masked(tmp_path: Path) -> None:
    docx = _create_fake_docx(tmp_path / "bad_dl.docx")
    full_token = "abcd999988887777wxyz"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/web-preview/api/upload":
            return httpx.Response(200, json={"code": 200, "data": {"id": "up_bad"}})
        if request.url.path == "/web-preview/api/convert":
            return httpx.Response(
                200, json={"code": 200, "data": {"download": full_token}}
            )
        # Even if Content-Type claims application/pdf, non-%PDF- bytes must fail!
        return httpx.Response(
            200,
            content=b"<html>not a pdf document</html>",
            headers={"Content-Type": "application/pdf"},
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    converter = WpsRemoteConverter(_make_wps_config(), http_client=client)

    with pytest.raises(WpsConversionError) as exc_info:
        converter.process(docx, tmp_path / "converted", PrintOptions(), job_id=12)

    err_text = str(exc_info.value)
    assert "不是有效 PDF" in err_text
    assert full_token not in err_text
    assert "abcd****wxyz" in err_text


def test_wps_corrupted_pdf_magic_fails_inspect_pdf(tmp_path: Path) -> None:
    docx = _create_fake_docx(tmp_path / "corrupt.docx")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/web-preview/api/upload":
            return httpx.Response(200, json={"code": 200, "data": {"id": "up_c"}})
        if request.url.path == "/web-preview/api/convert":
            return httpx.Response(
                200, json={"code": 200, "data": {"download": "tok_corrupt_1234"}}
            )
        return httpx.Response(200, content=b"%PDF-1.7\ncorrupted garbage")

    client = httpx.Client(transport=httpx.MockTransport(handler))
    converter = WpsRemoteConverter(_make_wps_config(), http_client=client)

    with pytest.raises(WpsConversionError, match="无法解析"):
        converter.process(docx, tmp_path / "converted", PrintOptions(), job_id=13)
    assert not (tmp_path / "converted" / "job_13" / "corrupt.pdf").exists()


def test_wps_http_failure_no_retry(tmp_path: Path) -> None:
    docx = _create_fake_docx(tmp_path / "fail_http.docx")
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(502, json={"msg": "Bad Gateway"})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    converter = WpsRemoteConverter(_make_wps_config(), http_client=client)

    with pytest.raises(WpsConversionError, match="HTTP 502"):
        converter.process(docx, tmp_path / "converted", PrintOptions(), job_id=14)
    assert attempts == 1  # No automatic retry


def test_wps_disabled_fails_explicitly_without_http_calls(
    app_config: AppConfig, tmp_path: Path
) -> None:
    docx = _create_fake_docx(tmp_path / "disabled.docx")
    called = False

    def fail_if_called(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(200)

    disabled_wps = _make_wps_config(enabled=False)
    client = httpx.Client(transport=httpx.MockTransport(fail_if_called))
    converter = WpsRemoteConverter(disabled_wps, http_client=client)

    # 1. Direct converter call
    with pytest.raises(WpsConversionError, match="未启用 Office 转换"):
        converter.process(docx, tmp_path / "converted", PrintOptions(), job_id=15)
    assert called is False

    # 2. Full service call with enabled=False -> explicit failure receipt, never silent
    cfg = replace(
        app_config,
        limits=LimitsConfig(),
        wps_remote=disabled_wps,
    )
    pipeline = DocumentPipeline(
        cfg.limits,
        wps_remote=disabled_wps,
        wps_converter=converter,
    )
    backend = MockPrinterBackend(cfg.mock_prints_dir)
    service = PrintBotService(
        cfg,
        downloader=LocalFileDownloader(),
        backend=backend,
        pipeline=pipeline,
    )
    msg = IncomingFileMessage(
        msg_id="msg_office_disabled",
        sender_staff_id="staff_owner_001",
        sender_nick="测试用户",
        conversation_type="1",
        msg_type="file",
        file_name=docx.name,
        download_code=f"local://{docx}",
        raw_local_path=docx,
    )
    outcome = service.handle_file_message(msg)
    assert outcome.accepted is False
    assert len(backend.calls) == 0
    assert len(outcome.replies) == 1
    assert "未启用 Office 转换" in outcome.replies[0]
    assert called is False


def test_docx_end_to_end_via_wps_mock_into_print_queue_and_cleanup(
    app_config: AppConfig, tmp_path: Path
) -> None:
    """验收项：.docx 经 WPS 远程后端（mock HTTP）进入 mock 打印队列并遵守清理策略。"""
    docx = _create_fake_docx(tmp_path / "项目方案.docx")
    pdf_bytes = create_pdf(tmp_path / "converted_ref.pdf", pages=4).read_bytes()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/web-preview/api/upload":
            return httpx.Response(200, json={"code": 200, "data": {"id": "doc_id_99"}})
        if request.url.path == "/web-preview/api/convert":
            return httpx.Response(
                200, json={"code": 200, "data": {"download": "dl_token_e2e_9999"}}
            )
        if request.url.path == "/web-preview/api/download/dl_token_e2e_9999":
            return httpx.Response(
                200, content=pdf_bytes, headers={"Content-Type": "application/pdf"}
            )
        return httpx.Response(404)

    wps_cfg = _make_wps_config()
    cfg = replace(app_config, limits=LimitsConfig(), wps_remote=wps_cfg)
    client = httpx.Client(transport=httpx.MockTransport(handler))
    pipeline = DocumentPipeline(
        cfg.limits,
        wps_remote=wps_cfg,
        wps_converter=WpsRemoteConverter(wps_cfg, http_client=client),
    )
    backend = MockPrinterBackend(cfg.mock_prints_dir)
    service = PrintBotService(
        cfg,
        downloader=LocalFileDownloader(),
        backend=backend,
        pipeline=pipeline,
    )

    msg = IncomingFileMessage(
        msg_id="msg_docx_e2e_001",
        sender_staff_id="staff_owner_001",
        sender_nick="测试用户",
        conversation_type="1",
        msg_type="file",
        file_name="项目方案.docx",
        download_code=f"local://{docx}",
        raw_local_path=docx,
    )
    outcome = service.handle_file_message(msg)

    assert outcome.accepted is True
    assert outcome.job is not None
    assert outcome.job.status == JobStatus.DONE
    assert outcome.job.page_count == 4
    assert outcome.job.converted_path is not None
    assert outcome.job.converted_path.endswith(".pdf")
    assert len(outcome.replies) == 2
    assert outcome.replies[0] == "已收到《项目方案.docx》，共 4 页，打印中"
    assert "已提交到 1 号机打印队列" in outcome.replies[1]
    assert all("打印成功" not in r for r in outcome.replies)

    assert len(backend.calls) == 1
    assert backend.calls[0]["page_count"] == 4

    # Both downloaded .docx and converted .pdf are cleaned up after 10 minutes
    src_copy = Path(outcome.job.source_path)
    pdf_copy = Path(outcome.job.converted_path)
    assert src_copy.is_file()
    assert pdf_copy.is_file()
    cleaned = service.run_cleanup(now=datetime.now(timezone.utc) + timedelta(minutes=11))
    assert cleaned == 1
    assert not src_copy.exists()
    assert not pdf_copy.exists()


def test_docx_simulate_cli_with_mocked_wps_http(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """用项目现有 simulate + mock 打印后端跑通 .docx -> WPS(mock HTTP) -> 打印队列完整流程。"""
    docx = _create_fake_docx(tmp_path / "会议纪要.docx")
    pdf_bytes = create_pdf(tmp_path / "sim_out.pdf", pages=2).read_bytes()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/web-preview/api/upload":
            return httpx.Response(200, json={"code": 200, "data": {"id": "sim_up_1"}})
        if request.url.path == "/web-preview/api/convert":
            return httpx.Response(
                200, json={"code": 200, "data": {"download": "sim_dl_token_1234"}}
            )
        if request.url.path == "/web-preview/api/download/sim_dl_token_1234":
            return httpx.Response(
                200, content=pdf_bytes, headers={"Content-Type": "application/pdf"}
            )
        return httpx.Response(404)

    real_client_cls = httpx.Client

    def mock_client_factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return real_client_cls(*args, **kwargs)

    monkeypatch.setattr("app.wps_converter.httpx.Client", mock_client_factory)

    cfg_path = tmp_path / "sim_wps_config.yaml"
    cfg_path.write_text(
        f"""
backend: mock
work_dir: {tmp_path / 'work'}
printers:
  "1": "Sim-Office-Printer"
default_printer: "1"
security:
  allowed_staff_ids: ["staff_owner_001"]
wps_remote:
  enabled: true
  base_url: "{FAKE_BASE_URL}"
""",
        encoding="utf-8",
    )

    rc = simulate.main(
        [str(docx), "--config", str(cfg_path), "--msg-id", "sim_docx_001"]
    )
    out = capsys.readouterr().out
    assert rc == 0
    assert "已收到《会议纪要.docx》，共 2 页，打印中" in out
    assert "已提交到 1 号机打印队列（《会议纪要.docx》，共 2 页）" in out
    assert '"status": "done"' in out
    assert "打印成功" not in out


def test_wps_failure_in_service_marks_failed_and_retains_24h(
    app_config: AppConfig, tmp_path: Path
) -> None:
    """远程转换失败时不回退本地引擎，落 failed、发失败回执并保留原件 24 小时。"""
    docx = _create_fake_docx(tmp_path / "出错文档.docx")
    wps_cfg = _make_wps_config()
    cfg = replace(app_config, limits=LimitsConfig(), wps_remote=wps_cfg)

    client = httpx.Client(
        transport=httpx.MockTransport(
            lambda req: httpx.Response(500, json={"msg": "内部转换异常"})
        )
    )
    pipeline = DocumentPipeline(
        cfg.limits,
        wps_remote=wps_cfg,
        wps_converter=WpsRemoteConverter(wps_cfg, http_client=client),
    )
    backend = MockPrinterBackend(cfg.mock_prints_dir)
    service = PrintBotService(
        cfg,
        downloader=LocalFileDownloader(),
        backend=backend,
        pipeline=pipeline,
    )
    msg = IncomingFileMessage(
        msg_id="msg_wps_fail_001",
        sender_staff_id="staff_owner_001",
        sender_nick="测试用户",
        conversation_type="1",
        msg_type="file",
        file_name="出错文档.docx",
        download_code=f"local://{docx}",
        raw_local_path=docx,
    )
    outcome = service.handle_file_message(msg)
    assert outcome.accepted is False
    assert outcome.job is not None
    assert outcome.job.status == JobStatus.FAILED
    assert len(backend.calls) == 0
    assert len(outcome.replies) == 1
    assert "失败" in outcome.replies[0]
    assert "24 小时" in outcome.replies[0]
    assert outcome.job.source_path is not None
    assert Path(outcome.job.source_path).is_file()

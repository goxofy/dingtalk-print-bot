"""WPS remote document conversion backend (Office documents -> PDF).

Protocol (three-step enterprise WPS document conversion API):
  1. POST /web-preview/api/upload          (multipart/form-data -> data.id)
  2. POST /web-preview/api/convert         (compact JSON + Content-Md5 + WPS-Date -> data.download)
  3. GET  /web-preview/api/download/{download}  (PDF bytes or JSON with secondary URL)

Design note (no local fallback):
  This project intentionally does NOT perform local Office conversion fallback
  (there is no local LibreOffice/Spire engine in MVP). Any remote service error
  raises WpsConversionError (a PipelineError subclass) so the service sends a
  clear failure receipt and keeps the original file under the 24-hour policy.
"""

from __future__ import annotations

import hashlib
import json
import logging
import mimetypes
import uuid
from email.utils import formatdate
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional
from urllib.parse import urlsplit

import httpx

from app.config import DEFAULT_OFFICE_EXTENSIONS, WpsRemoteConfig
from app.models import ConversionResult, PrintOptions
from app.pipeline import (
    DocumentConverter,
    InvalidDocumentError,
    WpsConversionError,
    inspect_pdf,
)

logger = logging.getLogger("dingtalk_print_bot.wps_converter")

PDF_SIGNATURE = b"%PDF-"
USER_AGENT = "dingtalk-print-bot/1.0"
DEFAULT_REFERER_PATH = "/web/feature"
_SUCCESS_CODES = frozenset({"0", "200", "success", "SUCCESS"})
_URL_CANDIDATE_KEYS = frozenset({"downloadUrl", "downloadURL", "url", "href", "path"})


def mask_download_token(token: str) -> str:
    """Mask download token so logs/errors expose at most first 4 and last 4 chars."""
    clean = str(token or "").strip()
    if not clean:
        return ""
    if len(clean) <= 8:
        return "****"
    return f"{clean[:4]}****{clean[-4:]}"


def _parse_truthy(value: object) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _build_service_url(base_url: str, path_or_url: str, default_path: str) -> str:
    candidate = (path_or_url or default_path).strip() or default_path
    if candidate.startswith(("http://", "https://")):
        return candidate
    if not candidate.startswith("/"):
        candidate = f"/{candidate}"
    return f"{base_url}{candidate}"


def _build_common_headers(
    base_url: str,
    *,
    accept: str,
    content_type: Optional[str] = None,
) -> dict[str, str]:
    split_res = urlsplit(base_url)
    origin = f"{split_res.scheme}://{split_res.netloc}" if split_res.scheme and split_res.netloc else ""
    referer_base = origin or base_url

    headers: dict[str, str] = {
        "Accept": accept,
        "User-Agent": USER_AGENT,
        "Referer": f"{referer_base}{DEFAULT_REFERER_PATH}",
    }
    if origin:
        headers["Origin"] = origin
    if content_type:
        headers["Content-Type"] = content_type
    return headers


def _encode_multipart_file(file_field_name: str, source_path: Path) -> tuple[str, bytes]:
    boundary = f"----DingTalkPrintBotBoundary{uuid.uuid4().hex}"
    mime_type = mimetypes.guess_type(source_path.name)[0] or "application/octet-stream"

    body = bytearray()
    body.extend(f"--{boundary}\r\n".encode("utf-8"))
    body.extend(
        (
            f'Content-Disposition: form-data; name="{file_field_name}"; '
            f'filename="{source_path.name}"\r\n'
        ).encode("utf-8")
    )
    body.extend(f"Content-Type: {mime_type}\r\n\r\n".encode("utf-8"))
    body.extend(source_path.read_bytes())
    body.extend(f"\r\n--{boundary}--\r\n".encode("utf-8"))

    return f"multipart/form-data; boundary={boundary}", bytes(body)


def _parse_json_object(raw: bytes, stage: str) -> dict[str, Any]:
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise WpsConversionError(f"WPS 远程转换{stage}响应不是合法 JSON") from exc
    if not isinstance(payload, dict):
        raise WpsConversionError(f"WPS 远程转换{stage}返回了非对象 JSON")
    return payload


def _ensure_remote_success(payload: Mapping[str, Any], stage: str) -> None:
    code = payload.get("code")
    if code is not None and str(code) not in _SUCCESS_CODES:
        msg = str(payload.get("msg") or payload.get("message") or "未知错误").strip()
        raise WpsConversionError(f"WPS 远程转换{stage}失败（code={code}）: {msg}")

    if "success" in payload and not _parse_truthy(payload.get("success")):
        msg = str(payload.get("msg") or payload.get("message") or "未知错误").strip()
        raise WpsConversionError(f"WPS 远程转换{stage}失败: {msg}")


def _extract_safe_http_error(resp: httpx.Response) -> str:
    """Extract a short, safe error detail from a failed JSON HTTP response without leaking document content."""
    content_type = resp.headers.get("content-type", "").lower()
    if "json" in content_type:
        try:
            payload = resp.json()
            if isinstance(payload, dict):
                detail = str(payload.get("msg") or payload.get("message") or "").strip()
                if detail:
                    return detail[:200]
        except Exception:
            pass
    reason = getattr(resp, "reason_phrase", "") or ""
    return reason.strip() or "服务端返回异常"


def _iter_url_candidates(value: object) -> Iterable[str]:
    if isinstance(value, Mapping):
        for key, nested in value.items():
            if key in _URL_CANDIDATE_KEYS and isinstance(nested, str):
                yield nested
            elif isinstance(nested, (Mapping, list)):
                yield from _iter_url_candidates(nested)
        return
    if isinstance(value, list):
        for item in value:
            yield from _iter_url_candidates(item)


def _normalize_url_candidate(url_or_path: str, base_url: str) -> str:
    candidate = url_or_path.strip()
    if not candidate:
        return ""
    if candidate.startswith(("http://", "https://")):
        return candidate
    if candidate.startswith("/"):
        return f"{base_url}{candidate}"
    return ""


class WpsRemoteConverter(DocumentConverter):
    """Converts Office documents to PDF using the company WPS remote web service.

    Note: No local Office conversion fallback is attempted on failure.
    """

    supported_extensions: tuple[str, ...] = DEFAULT_OFFICE_EXTENSIONS

    def __init__(
        self,
        config: WpsRemoteConfig,
        *,
        http_client: Optional[httpx.Client] = None,
    ) -> None:
        self.config = config
        self._http_client = http_client

    def _get_client(self) -> tuple[httpx.Client, bool]:
        if self._http_client is not None:
            return self._http_client, False
        client = httpx.Client(
            verify=self.config.verify_tls,
            timeout=self.config.timeout_sec,
            follow_redirects=True,
        )
        return client, True

    def _request(
        self,
        client: httpx.Client,
        method: str,
        url: str,
        *,
        headers: dict[str, str],
        content: Optional[bytes] = None,
        stage: str,
        safe_url_for_error: Optional[str] = None,
    ) -> httpx.Response:
        display_url = safe_url_for_error or url
        try:
            resp = client.request(
                method,
                url,
                headers=headers,
                content=content,
                timeout=self.config.timeout_sec,
            )
        except httpx.TimeoutException as exc:
            raise WpsConversionError(
                f"WPS 远程转换{stage}超时（>{self.config.timeout_sec}s）"
            ) from exc
        except httpx.HTTPError as exc:
            raise WpsConversionError(
                f"WPS 远程转换{stage}网络异常（{display_url}）: {type(exc).__name__}"
            ) from exc

        if resp.status_code >= 400:
            detail = _extract_safe_http_error(resp)
            raise WpsConversionError(
                f"WPS 远程转换{stage}失败: HTTP {resp.status_code} {detail}"
            )
        return resp

    def _download_pdf_bytes(
        self,
        client: httpx.Client,
        base_url: str,
        download_token: str,
    ) -> bytes:
        masked_token = mask_download_token(download_token)
        download_path = self.config.download_path.replace("{download}", download_token)
        masked_path = self.config.download_path.replace("{download}", masked_token)
        download_url = _build_service_url(
            base_url,
            download_path,
            "/web-preview/api/download/{download}",
        )
        masked_url = _build_service_url(
            base_url,
            masked_path,
            "/web-preview/api/download/{download}",
        )

        headers = _build_common_headers(
            base_url,
            accept="application/pdf, application/octet-stream, application/json, text/plain, */*",
        )
        resp = self._request(
            client,
            "GET",
            download_url,
            headers=headers,
            stage="下载",
            safe_url_for_error=masked_url,
        )
        raw = resp.content

        # Per WPS_CONVERSION_API.md section 5: if response is not PDF and is JSON,
        # follow candidate URLs from JSON (non-recursive).
        if not raw.startswith(PDF_SIGNATURE):
            content_type = resp.headers.get("content-type", "").lower()
            if "json" in content_type:
                payload = _parse_json_object(raw, "下载")
                for candidate in _iter_url_candidates(payload):
                    nested_url = _normalize_url_candidate(candidate, base_url)
                    if not nested_url or nested_url == download_url:
                        continue
                    nested_resp = self._request(
                        client,
                        "GET",
                        nested_url,
                        headers=headers,
                        stage="二次下载",
                        safe_url_for_error=masked_url,
                    )
                    raw = nested_resp.content
                    if raw.startswith(PDF_SIGNATURE):
                        break

        if not raw.startswith(PDF_SIGNATURE):
            raise WpsConversionError(
                f"WPS 远程转换下载结果不是有效 PDF（token={masked_token}）"
            )
        return raw

    def process(
        self,
        source_path: Path,
        output_dir: Path,
        options: PrintOptions,
        *,
        job_id: int,
    ) -> ConversionResult:
        if not self.config.enabled:
            raise WpsConversionError("未启用 Office 转换")

        base_url = self.config.base_url
        if not base_url:
            raise WpsConversionError("已启用 WPS 远程转换，但未配置 wps_remote.base_url")

        upload_url = _build_service_url(
            base_url, self.config.upload_path, "/web-preview/api/upload"
        )
        convert_url = _build_service_url(
            base_url, self.config.convert_path, "/web-preview/api/convert"
        )

        client, should_close = self._get_client()
        try:
            # Step 1: Upload source Office document
            multipart_ct, upload_body = _encode_multipart_file(
                self.config.file_field, source_path
            )
            upload_headers = _build_common_headers(
                base_url,
                accept="application/json, text/plain, */*",
                content_type=multipart_ct,
            )
            upload_resp = self._request(
                client,
                "POST",
                upload_url,
                headers=upload_headers,
                content=upload_body,
                stage="上传",
            )
            upload_payload = _parse_json_object(upload_resp.content, "上传")
            _ensure_remote_success(upload_payload, "上传")

            upload_data = upload_payload.get("data")
            if not isinstance(upload_data, dict):
                raise WpsConversionError("WPS 远程转换上传成功，但响应缺少 data 对象")
            upload_id = str(upload_data.get("id") or "").strip()
            if not upload_id:
                raise WpsConversionError("WPS 远程转换上传成功，但响应缺少 data.id")

            # Step 2: Request PDF conversion (compact UTF-8 JSON + MD5 + fresh WPS-Date)
            convert_body = json.dumps(
                {"id": upload_id, "targetFileFormat": self.config.target_format},
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode("utf-8")
            convert_headers = _build_common_headers(
                base_url,
                accept="application/json",
                content_type="application/json",
            )
            convert_headers["Content-Md5"] = hashlib.md5(convert_body).hexdigest()
            convert_headers["WPS-Date"] = formatdate(usegmt=True)

            convert_resp = self._request(
                client,
                "POST",
                convert_url,
                headers=convert_headers,
                content=convert_body,
                stage="转换",
            )
            convert_payload = _parse_json_object(convert_resp.content, "转换")
            _ensure_remote_success(convert_payload, "转换")

            convert_data = convert_payload.get("data")
            if not isinstance(convert_data, dict):
                raise WpsConversionError("WPS 远程转换成功，但响应缺少 data 对象")
            download_token = str(convert_data.get("download") or "").strip()
            if not download_token:
                raise WpsConversionError("WPS 远程转换成功，但响应缺少 data.download")

            logger.info(
                "WPS 远程转换成功 job_id=%s file=%s token=%s",
                job_id,
                source_path.name,
                mask_download_token(download_token),
            )

            # Step 3: Download converted PDF and verify %PDF- signature
            pdf_bytes = self._download_pdf_bytes(client, base_url, download_token)
        finally:
            if should_close:
                client.close()

        job_out_dir = output_dir / f"job_{job_id}"
        job_out_dir.mkdir(parents=True, exist_ok=True)
        out_pdf = job_out_dir / f"{source_path.stem}.pdf"
        out_pdf.write_bytes(pdf_bytes)

        # Verify converted PDF is parseable and count pages via existing inspect_pdf()
        try:
            page_count, orientation = inspect_pdf(out_pdf)
        except InvalidDocumentError as exc:
            out_pdf.unlink(missing_ok=True)
            raise WpsConversionError(
                f"WPS 远程转换返回的 PDF 无法解析: {exc}"
            ) from exc

        return ConversionResult(
            pdf_path=out_pdf,
            page_count=page_count,
            orientation=orientation,
            converted_from_image=False,
            detected_ext=source_path.suffix.lower(),
        )

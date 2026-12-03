"""File downloaders for DingTalk OpenAPI (production) and local files (simulation)."""

from __future__ import annotations

import re
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import httpx

from app.config import DingTalkCredentials
from app.models import IncomingFileMessage

DINGTALK_API_BASE = "https://api.dingtalk.com"
_CHUNK_SIZE = 64 * 1024  # 64 KiB


class DownloadError(Exception):
    """Raised when downloading a message attachment fails."""


class FileTooLargeError(DownloadError):
    """Raised when a file exceeds the configured maximum byte size."""


@dataclass(frozen=True)
class DownloadedFile:
    """Metadata for a file downloaded into the local workspace."""

    local_path: Path
    file_size: int
    file_name: str


def sanitize_filename(name: str, fallback: str = "document") -> str:
    """Strip unsafe path segments and control characters from a filename."""
    cleaned = Path(name).name.strip() if name else ""
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", cleaned)
    cleaned = cleaned.strip(". ")
    return cleaned or fallback


def detect_extension_from_bytes(header: bytes) -> str:
    """Detect common supported file types from file magic bytes."""
    if header.startswith(b"%PDF-"):
        return ".pdf"
    if header.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if header.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if header.startswith(b"PK\x03\x04"):
        return ".zip"
    return ""


class FileDownloader(ABC):
    """Abstract interface for fetching incoming message files immediately."""

    @abstractmethod
    def download(
        self,
        msg: IncomingFileMessage,
        *,
        job_id: int,
        dest_dir: Path,
        max_bytes: int,
    ) -> DownloadedFile:
        """Download file into dest_dir/<job_id>/ enforcing max_bytes."""


class LocalFileDownloader(FileDownloader):
    """Simulation downloader that copies a local file into the workspace."""

    def download(
        self,
        msg: IncomingFileMessage,
        *,
        job_id: int,
        dest_dir: Path,
        max_bytes: int,
    ) -> DownloadedFile:
        source_path = msg.raw_local_path
        if source_path is None and msg.download_code.startswith("local://"):
            source_path = Path(msg.download_code.removeprefix("local://"))

        if source_path is None:
            raise DownloadError("模拟下载失败：未提供本地文件路径")

        source_path = Path(source_path)
        if not source_path.is_file():
            raise DownloadError(f"本地文件不存在: {source_path}")

        actual_size = source_path.stat().st_size
        if actual_size > max_bytes:
            raise FileTooLargeError(
                f"文件大小 {actual_size / (1024 * 1024):.2f}MB 超过上限 "
                f"{max_bytes / (1024 * 1024):.0f}MB"
            )

        safe_name = sanitize_filename(msg.file_name or source_path.name)
        job_dir = dest_dir / f"job_{job_id}"
        job_dir.mkdir(parents=True, exist_ok=True)
        target_path = job_dir / safe_name

        total_copied = 0
        with source_path.open("rb") as src, target_path.open("wb") as dst:
            while True:
                chunk = src.read(_CHUNK_SIZE)
                if not chunk:
                    break
                total_copied += len(chunk)
                if total_copied > max_bytes:
                    dst.close()
                    target_path.unlink(missing_ok=True)
                    raise FileTooLargeError(
                        f"文件大小超过上限 {max_bytes / (1024 * 1024):.0f}MB"
                    )
                dst.write(chunk)

        return DownloadedFile(
            local_path=target_path,
            file_size=total_copied,
            file_name=safe_name,
        )


class DingTalkFileDownloader(FileDownloader):
    """Production downloader using DingTalk enterprise internal app OpenAPI.

    Immediately exchanges temporary downloadCode via
    POST /v1.0/robot/messageFiles/download and streams the original file to disk.
    """

    def __init__(
        self,
        credentials: DingTalkCredentials,
        *,
        timeout_seconds: float = 60.0,
        api_base: str = DINGTALK_API_BASE,
        http_client: Optional[httpx.Client] = None,
    ) -> None:
        self.credentials = credentials
        self.timeout_seconds = timeout_seconds
        self.api_base = api_base.rstrip("/")
        self._http_client = http_client
        self._cached_token: Optional[str] = None
        self._token_expires_at: float = 0.0

    def _get_client(self) -> httpx.Client:
        if self._http_client is not None:
            return self._http_client
        return httpx.Client(timeout=self.timeout_seconds, follow_redirects=True)

    def get_access_token(self) -> str:
        """Obtain and cache DingTalk enterprise app accessToken."""
        now = time.monotonic()
        if self._cached_token and now < self._token_expires_at:
            return self._cached_token

        if not self.credentials.client_id or not self.credentials.client_secret:
            raise DownloadError("缺少 DINGTALK_CLIENT_ID 或 DINGTALK_CLIENT_SECRET")

        close_after = self._http_client is None
        client = self._get_client()
        try:
            resp = client.post(
                f"{self.api_base}/v1.0/oauth2/accessToken",
                json={
                    "appKey": self.credentials.client_id,
                    "appSecret": self.credentials.client_secret,
                },
            )
            resp.raise_for_status()
            data = resp.json()
        except Exception as exc:
            raise DownloadError(f"获取钉钉 accessToken 失败: {exc}") from exc
        finally:
            if close_after:
                client.close()

        token = data.get("accessToken")
        expire_in = int(data.get("expireIn", 7200))
        if not token:
            raise DownloadError(f"钉钉返回异常，未包含 accessToken: {data}")

        # Refresh 120s before actual expiration
        self._cached_token = str(token)
        self._token_expires_at = now + max(expire_in - 120, 60)
        return self._cached_token

    def exchange_download_url(self, download_code: str) -> str:
        """Immediately exchange temporary downloadCode for a temporary downloadUrl."""
        if not download_code:
            raise DownloadError("消息缺少 downloadCode")
        if not self.credentials.robot_code:
            raise DownloadError("缺少 DINGTALK_ROBOT_CODE")

        token = self.get_access_token()
        close_after = self._http_client is None
        client = self._get_client()
        try:
            resp = client.post(
                f"{self.api_base}/v1.0/robot/messageFiles/download",
                headers={
                    "x-acs-dingtalk-access-token": token,
                    "Content-Type": "application/json",
                },
                json={
                    "downloadCode": download_code,
                    "robotCode": self.credentials.robot_code,
                },
            )
            resp.raise_for_status()
            data = resp.json()
        except Exception as exc:
            raise DownloadError(
                f"换取钉钉文件下载链接失败（downloadCode 可能已过期）: {exc}"
            ) from exc
        finally:
            if close_after:
                client.close()

        download_url = data.get("downloadUrl")
        if not download_url:
            raise DownloadError(f"钉钉未返回 downloadUrl: {data}")
        return str(download_url)

    def download(
        self,
        msg: IncomingFileMessage,
        *,
        job_id: int,
        dest_dir: Path,
        max_bytes: int,
    ) -> DownloadedFile:
        download_url = self.exchange_download_url(msg.download_code)
        safe_name = sanitize_filename(
            msg.file_name,
            fallback=f"file_{job_id}",
        )
        job_dir = dest_dir / f"job_{job_id}"
        job_dir.mkdir(parents=True, exist_ok=True)
        temp_path = job_dir / f"{safe_name}.part"

        close_after = self._http_client is None
        client = self._get_client()
        total_written = 0
        header_bytes = b""
        try:
            with client.stream("GET", download_url) as resp:
                resp.raise_for_status()
                content_length = resp.headers.get("Content-Length")
                if content_length and content_length.isdigit():
                    if int(content_length) > max_bytes:
                        raise FileTooLargeError(
                            f"文件大小 {int(content_length) / (1024 * 1024):.2f}MB "
                            f"超过上限 {max_bytes / (1024 * 1024):.0f}MB"
                        )
                with temp_path.open("wb") as fh:
                    for chunk in resp.iter_bytes(chunk_size=_CHUNK_SIZE):
                        if not chunk:
                            continue
                        if len(header_bytes) < 16:
                            header_bytes += chunk[: 16 - len(header_bytes)]
                        total_written += len(chunk)
                        if total_written > max_bytes:
                            raise FileTooLargeError(
                                f"文件大小超过上限 {max_bytes / (1024 * 1024):.0f}MB"
                            )
                        fh.write(chunk)
        except FileTooLargeError:
            temp_path.unlink(missing_ok=True)
            raise
        except Exception as exc:
            temp_path.unlink(missing_ok=True)
            raise DownloadError(f"下载钉钉文件原件失败: {exc}") from exc
        finally:
            if close_after:
                client.close()

        # If picture message lacked an extension, infer from file header
        final_name = safe_name
        if not Path(final_name).suffix:
            inferred_ext = detect_extension_from_bytes(header_bytes)
            if inferred_ext:
                final_name = f"{final_name}{inferred_ext}"

        target_path = job_dir / final_name
        temp_path.replace(target_path)

        return DownloadedFile(
            local_path=target_path,
            file_size=total_written,
            file_name=final_name,
        )

"""Windows production backend using SumatraPDF portable silent printing."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Callable, Optional

from app.models import PrinterConfig, PrintOptions, PrintResult, utc_now_iso
from app.print_backends.base import PrintBackendError, PrinterBackend


class SumatraPrinterBackend(PrinterBackend):
    """Submits PDF files via SumatraPDF portable CLI on Windows."""

    name = "sumatra"

    def __init__(
        self,
        executable_path: str,
        *,
        timeout_seconds: int = 60,
        runner: Optional[Callable[..., subprocess.CompletedProcess]] = None,
    ) -> None:
        self.executable_path = executable_path
        self.timeout_seconds = timeout_seconds
        self._runner = runner or subprocess.run

    @staticmethod
    def build_print_settings(options: PrintOptions) -> str:
        """Build SumatraPDF -print-settings comma-separated argument string.

        Note: When options.auto_rotate is True, we omit explicit portrait/landscape
        flags so SumatraPDF automatically rotates landscape pages to fit the paper.
        """
        parts: list[str] = []
        parts.append("fit" if options.fit else "noscale")
        if options.paper:
            parts.append(f"paper={options.paper}")
        parts.append("duplex" if options.duplex else "simplex")
        parts.append(f"{max(options.copies, 1)}x")
        if not options.auto_rotate:
            parts.append("portrait")
        return ",".join(parts)

    def build_command(
        self,
        path: Path,
        printer: PrinterConfig,
        options: PrintOptions,
    ) -> list[str]:
        settings = self.build_print_settings(options)
        return [
            self.executable_path,
            "-print-to",
            printer.system_name,
            "-silent",
            "-print-settings",
            settings,
            str(path),
        ]

    def print_pdf(
        self,
        path: Path,
        printer: PrinterConfig,
        options: PrintOptions,
    ) -> PrintResult:
        pdf_path = Path(path)
        if not pdf_path.is_file():
            raise PrintBackendError(f"待打印 PDF 不存在: {pdf_path}")

        cmd = self.build_command(pdf_path, printer, options)
        try:
            proc = self._runner(
                cmd,
                capture_output=True,
                text=True,
                timeout=self.timeout_seconds,
                check=False,
            )
        except FileNotFoundError as exc:
            raise PrintBackendError(
                f"未找到 SumatraPDF 可执行文件: {self.executable_path}"
            ) from exc
        except subprocess.TimeoutExpired as exc:
            raise PrintBackendError(
                f"SumatraPDF 提交打印超时（>{self.timeout_seconds}s）"
            ) from exc
        except Exception as exc:
            raise PrintBackendError(f"调用 SumatraPDF 异常: {exc}") from exc

        if proc.returncode != 0:
            stderr = (proc.stderr or "").strip()
            stdout = (proc.stdout or "").strip()
            detail = stderr or stdout or f"退出码 {proc.returncode}"
            raise PrintBackendError(f"SumatraPDF 提交打印失败: {detail}")

        return PrintResult(
            backend=self.name,
            printer_id=printer.printer_id,
            printer_name=printer.system_name,
            pdf_path=str(pdf_path),
            submitted_at=utc_now_iso(),
            command=cmd,
        )

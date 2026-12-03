"""macOS/Linux CUPS backend using `lp`, with optional brlaser raster-to-raw pipeline."""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Callable, Optional

from app.models import PrinterConfig, PrintOptions, PrintResult, utc_now_iso
from app.print_backends.base import PrintBackendError, PrinterBackend


class CupsPrinterBackend(PrinterBackend):
    """Submits PDF files via CUPS `lp` command.

    When a printer has `driver == "brlaser"` (e.g. Brother brlaser-supported monochrome laser printers on macOS),
    renders the PDF via `cgpdftoraster` + `rastertobrlaser` using the configured
    PPD (`br1600.ppd`) and submits the resulting PJL/brlaser stream with
    `lp -d <queue> -o raw` so CUPS passes the bytes directly to socket://IP:9100
    without invoking Generic PostScript filters.
    """

    name = "cups"

    def __init__(
        self,
        lp_command: str = "lp",
        *,
        timeout_seconds: int = 60,
        brlaser_filter_path: str = "",
        brlaser_ppd_path: str = "",
        cgpdftoraster_path: str = "/usr/libexec/cups/filter/cgpdftoraster",
        runner: Optional[Callable[..., subprocess.CompletedProcess]] = None,
    ) -> None:
        self.lp_command = lp_command
        self.timeout_seconds = timeout_seconds
        self.brlaser_filter_path = brlaser_filter_path
        self.brlaser_ppd_path = brlaser_ppd_path
        self.cgpdftoraster_path = cgpdftoraster_path
        self._runner = runner or subprocess.run

    def build_command(
        self,
        path: Path,
        printer: PrinterConfig,
        options: PrintOptions,
    ) -> list[str]:
        cmd = [
            self.lp_command,
            "-d",
            printer.system_name,
            "-n",
            str(max(options.copies, 1)),
            "-o",
            f"media={options.paper or 'A4'}",
            "-o",
            "sides=two-sided-long-edge" if options.duplex else "sides=one-sided",
        ]
        if options.fit:
            cmd.extend(["-o", "fit-to-page"])
        if not options.auto_rotate:
            cmd.extend(["-o", "orientation-requested=3"])
        if options.color_mode == "color":
            cmd.extend(["-o", "print-color-mode=color", "-o", "ColorModel=RGB"])
        elif options.color_mode == "bw":
            cmd.extend(["-o", "print-color-mode=monochrome", "-o", "ColorModel=Gray"])
        if options.page_set in ("odd", "even"):
            cmd.extend(["-o", f"page-set={options.page_set}"])
        cmd.append(str(path))
        return cmd

    def build_raw_command(
        self,
        prn_path: Path,
        printer: PrinterConfig,
        title: str,
    ) -> list[str]:
        return [
            self.lp_command,
            "-d",
            printer.system_name,
            "-o",
            "raw",
            "-t",
            title,
            str(prn_path),
        ]

    @staticmethod
    def _parse_job_id(stdout: str) -> Optional[str]:
        if not stdout:
            return None
        match = re.search(r"request id is\s+(\S+)", stdout)
        if match:
            return match.group(1)
        # Chinese macOS locale: "请求id是Printer_SiteA-14（1个文件）"
        match_zh = re.search(r"请求\s*id\s*是\s*([^\s（(]+)", stdout)
        if match_zh:
            return match_zh.group(1)
        return None

    def _print_via_brlaser_raw(
        self,
        pdf_path: Path,
        printer: PrinterConfig,
        options: PrintOptions,
    ) -> PrintResult:
        ppd_path = Path(printer.ppd_path or self.brlaser_ppd_path)
        filter_path = Path(self.brlaser_filter_path)
        cgpdf_path = Path(self.cgpdftoraster_path)

        if not self.brlaser_filter_path or not filter_path.is_file():
            raise PrintBackendError(
                f"未找到 brlaser 滤镜可执行文件: {self.brlaser_filter_path or '(未配置)'}"
            )
        if not str(ppd_path) or not ppd_path.is_file():
            raise PrintBackendError(
                f"未找到 brlaser PPD 文件: {ppd_path or '(未配置)'}"
            )
        if not cgpdf_path.is_file():
            raise PrintBackendError(
                f"未找到 PDF 光栅化工具 cgpdftoraster: {cgpdf_path}"
            )

        env = os.environ.copy()
        env["PPD"] = str(ppd_path)
        copies_str = str(max(options.copies, 1))
        filter_opts = [f"media={options.paper or 'A4'}"]
        if options.fit:
            filter_opts.append("fit-to-page")
        if options.page_set in ("odd", "even"):
            filter_opts.append(f"page-set={options.page_set}")
        filter_opts_str = " ".join(filter_opts)
        job_title = pdf_path.stem[:64] or "print-job"

        cg_cmd = [
            str(cgpdf_path),
            "1",
            "bot",
            job_title,
            copies_str,
            filter_opts_str,
            str(pdf_path),
        ]
        br_cmd = [
            str(filter_path),
            "1",
            "bot",
            job_title,
            copies_str,
            filter_opts_str,
        ]

        try:
            p1 = self._runner(
                cg_cmd,
                env=env,
                capture_output=True,
                timeout=self.timeout_seconds,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise PrintBackendError(
                f"PDF 光栅化超时（>{self.timeout_seconds}s）"
            ) from exc
        except Exception as exc:
            raise PrintBackendError(f"调用 cgpdftoraster 异常: {exc}") from exc

        if p1.returncode != 0 or not p1.stdout:
            detail = (
                p1.stderr.decode("utf-8", errors="replace").strip()
                if isinstance(p1.stderr, bytes)
                else str(p1.stderr or "").strip()
            )
            raise PrintBackendError(
                f"PDF 光栅化失败（退出码 {p1.returncode}）: {detail[:200]}"
            )

        try:
            p2 = self._runner(
                br_cmd,
                input=p1.stdout,
                env=env,
                capture_output=True,
                timeout=self.timeout_seconds,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise PrintBackendError(
                f"brlaser 编码超时（>{self.timeout_seconds}s）"
            ) from exc
        except Exception as exc:
            raise PrintBackendError(f"调用 rastertobrlaser 异常: {exc}") from exc

        if p2.returncode != 0 or not p2.stdout or b"@PJL" not in p2.stdout:
            detail = (
                p2.stderr.decode("utf-8", errors="replace").strip()
                if isinstance(p2.stderr, bytes)
                else str(p2.stderr or "").strip()
            )
            raise PrintBackendError(
                f"brlaser 渲染失败（退出码 {p2.returncode}）: {detail[:200]}"
            )

        tmp_fd, tmp_name = tempfile.mkstemp(prefix="brlaser_", suffix=".prn")
        tmp_prn = Path(tmp_name)
        try:
            with os.fdopen(tmp_fd, "wb") as fh:
                fh.write(p2.stdout)

            lp_cmd = self.build_raw_command(tmp_prn, printer, title=job_title)
            try:
                proc = self._runner(
                    lp_cmd,
                    capture_output=True,
                    text=True,
                    timeout=self.timeout_seconds,
                    check=False,
                )
            except FileNotFoundError as exc:
                raise PrintBackendError(f"未找到 lp 命令: {self.lp_command}") from exc
            except subprocess.TimeoutExpired as exc:
                raise PrintBackendError(
                    f"CUPS lp 提交 brlaser 原始任务超时（>{self.timeout_seconds}s）"
                ) from exc
            except Exception as exc:
                raise PrintBackendError(f"调用 CUPS lp 异常: {exc}") from exc

            if proc.returncode != 0:
                detail = (proc.stderr or proc.stdout or f"退出码 {proc.returncode}").strip()
                raise PrintBackendError(f"CUPS 提交打印失败: {detail}")

            return PrintResult(
                backend=f"{self.name}+brlaser",
                printer_id=printer.printer_id,
                printer_name=printer.system_name,
                pdf_path=str(pdf_path),
                submitted_at=utc_now_iso(),
                command=lp_cmd,
                external_job_id=self._parse_job_id(proc.stdout or ""),
            )
        finally:
            tmp_prn.unlink(missing_ok=True)

    def print_pdf(
        self,
        path: Path,
        printer: PrinterConfig,
        options: PrintOptions,
    ) -> PrintResult:
        pdf_path = Path(path)
        if not pdf_path.is_file():
            raise PrintBackendError(f"待打印 PDF 不存在: {pdf_path}")

        if printer.driver == "brlaser":
            return self._print_via_brlaser_raw(pdf_path, printer, options)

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
            raise PrintBackendError(f"未找到 lp 命令: {self.lp_command}") from exc
        except subprocess.TimeoutExpired as exc:
            raise PrintBackendError(
                f"CUPS lp 提交打印超时（>{self.timeout_seconds}s）"
            ) from exc
        except Exception as exc:
            raise PrintBackendError(f"调用 CUPS lp 异常: {exc}") from exc

        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or f"退出码 {proc.returncode}").strip()
            raise PrintBackendError(f"CUPS 提交打印失败: {detail}")

        return PrintResult(
            backend=self.name,
            printer_id=printer.printer_id,
            printer_name=printer.system_name,
            pdf_path=str(pdf_path),
            submitted_at=utc_now_iso(),
            command=cmd,
            external_job_id=self._parse_job_id(proc.stdout or ""),
        )

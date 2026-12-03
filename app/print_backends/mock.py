"""Mock printer backend for local development and automated testing."""

from __future__ import annotations

import json
import uuid
from dataclasses import asdict
from pathlib import Path
from typing import Optional

from app.models import PrinterConfig, PrintOptions, PrintResult, utc_now_iso
from app.pipeline import inspect_pdf
from app.print_backends.base import PrintBackendError, PrinterBackend


class MockPrinterBackend(PrinterBackend):
    """Records print invocations as JSON files without touching physical printers."""

    name = "mock"

    def __init__(
        self,
        records_dir: Path,
        *,
        fail_with: Optional[str] = None,
    ) -> None:
        self.records_dir = Path(records_dir)
        self.records_dir.mkdir(parents=True, exist_ok=True)
        self.fail_with = fail_with
        self.calls: list[dict] = []

    @property
    def log_file(self) -> Path:
        return self.records_dir / "mock_print_history.jsonl"

    def print_pdf(
        self,
        path: Path,
        printer: PrinterConfig,
        options: PrintOptions,
    ) -> PrintResult:
        pdf_path = Path(path)
        if not pdf_path.is_file():
            raise PrintBackendError(f"待打印 PDF 不存在: {pdf_path}")

        if self.fail_with:
            raise PrintBackendError(self.fail_with)

        page_count, orientation = inspect_pdf(pdf_path)
        submitted_at = utc_now_iso()
        job_uid = uuid.uuid4().hex[:12]
        record_path = self.records_dir / f"print_{job_uid}.json"

        record = {
            "mock_job_id": job_uid,
            "backend": self.name,
            "submitted_at": submitted_at,
            "printer_id": printer.printer_id,
            "printer_name": printer.system_name,
            "pdf_path": str(pdf_path),
            "pdf_size_bytes": pdf_path.stat().st_size,
            "page_count": page_count,
            "orientation": orientation.value,
            "options": asdict(options),
        }

        record_path.write_text(
            json.dumps(record, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        with self.log_file.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")

        self.calls.append(record)

        return PrintResult(
            backend=self.name,
            printer_id=printer.printer_id,
            printer_name=printer.system_name,
            pdf_path=str(pdf_path),
            submitted_at=submitted_at,
            command=["mock-print", "--printer", printer.system_name, str(pdf_path)],
            record_path=str(record_path),
            external_job_id=job_uid,
        )

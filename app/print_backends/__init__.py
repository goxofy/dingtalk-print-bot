"""Printer backend factory and exports."""

from __future__ import annotations

from app.config import AppConfig
from app.print_backends.base import PrintBackendError, PrinterBackend
from app.print_backends.cups import CupsPrinterBackend
from app.print_backends.mock import MockPrinterBackend
from app.print_backends.sumatra import SumatraPrinterBackend


def create_printer_backend(config: AppConfig) -> PrinterBackend:
    """Instantiate the configured printer backend."""
    backend_name = config.backend.lower()
    if backend_name == "mock":
        return MockPrinterBackend(records_dir=config.mock_prints_dir)
    if backend_name == "sumatra":
        return SumatraPrinterBackend(
            executable_path=config.sumatra.executable_path,
            timeout_seconds=config.sumatra.timeout_seconds,
        )
    if backend_name == "cups":
        return CupsPrinterBackend(
            lp_command=config.cups.lp_command,
            timeout_seconds=config.cups.timeout_seconds,
            brlaser_filter_path=config.cups.brlaser_filter_path,
            brlaser_ppd_path=config.cups.brlaser_ppd_path,
            cgpdftoraster_path=config.cups.cgpdftoraster_path,
        )
    raise ValueError(f"未知的打印后端: {config.backend}")


__all__ = [
    "CupsPrinterBackend",
    "MockPrinterBackend",
    "PrintBackendError",
    "PrinterBackend",
    "SumatraPrinterBackend",
    "create_printer_backend",
]

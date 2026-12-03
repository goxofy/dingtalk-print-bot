"""Unified printer backend abstraction."""

from __future__ import annotations

from abc import ABC, abstractmethod
from pathlib import Path

from app.models import PrinterConfig, PrintOptions, PrintResult


class PrintBackendError(Exception):
    """Raised when submitting a PDF to the underlying print backend fails."""


class PrinterBackend(ABC):
    """Abstract interface implemented by mock, sumatra, and cups backends."""

    name: str = "base"

    @abstractmethod
    def print_pdf(
        self,
        path: Path,
        printer: PrinterConfig,
        options: PrintOptions,
    ) -> PrintResult:
        """Submit a PDF file to the target printer queue."""

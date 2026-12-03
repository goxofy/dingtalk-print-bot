"""Shared pytest fixtures and synthetic PDF/image generators."""

from __future__ import annotations

from pathlib import Path

import pytest
from PIL import Image
from pypdf import PdfWriter

from app.config import (
    AppConfig,
    CupsConfig,
    DingTalkCredentials,
    LimitsConfig,
    RetentionConfig,
    SumatraConfig,
)
from app.models import PrinterConfig, PrintOptions


def create_pdf(
    path: Path,
    *,
    pages: int = 1,
    width: float = 595.28,
    height: float = 841.89,
    rotate: int = 0,
) -> Path:
    """Create a valid multi-page PDF with specified dimensions and /Rotate."""
    writer = PdfWriter()
    for _ in range(pages):
        page = writer.add_blank_page(width=width, height=height)
        if rotate:
            page.rotate(rotate)
    with path.open("wb") as fh:
        writer.write(fh)
    return path


def create_image(
    path: Path,
    *,
    size: tuple[int, int] = (800, 1200),
    mode: str = "RGB",
    color: tuple = (40, 120, 200),
    img_format: str = "JPEG",
) -> Path:
    """Create a valid test image (JPG or PNG)."""
    img = Image.new(mode, size, color)
    img.save(path, format=img_format)
    return path


@pytest.fixture()
def app_config(tmp_path: Path) -> AppConfig:
    """Isolated AppConfig pointing to tmp_path."""
    cfg = AppConfig(
        backend="mock",
        work_dir=tmp_path / "work",
        printers={
            "1": PrinterConfig(printer_id="1", system_name="HP LaserJet Pro M428"),
        },
        default_printer="1",
        print_defaults=PrintOptions(
            paper="A4",
            copies=1,
            duplex=False,
            auto_rotate=True,
            fit=True,
        ),
        limits=LimitsConfig(
            max_file_size_mb=50,
            allowed_extensions=(".pdf", ".jpg", ".jpeg", ".png"),
        ),
        retention=RetentionConfig(
            success_delete_seconds=600,
            failed_delete_seconds=86400,
            cleanup_interval_seconds=60,
        ),
        allowed_staff_ids=frozenset({"staff_owner_001"}),
        sumatra=SumatraConfig(executable_path="C:\\Tools\\SumatraPDF.exe"),
        cups=CupsConfig(lp_command="lp"),
        credentials=DingTalkCredentials(
            client_id="test_client_id",
            client_secret="test_client_secret",
            robot_code="test_robot_code",
        ),
    )
    cfg.ensure_directories()
    return cfg

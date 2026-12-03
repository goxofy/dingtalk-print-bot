"""Unit tests for document validation, PDF inspection, and image-to-A4 PDF conversion."""

from __future__ import annotations

import zipfile
from pathlib import Path

import pytest
from pypdf import PdfReader

from app.config import LimitsConfig
from app.models import PageOrientation, PrintOptions
from app.pipeline import (
    DocumentPipeline,
    FileSizeExceededError,
    InvalidDocumentError,
    UnsupportedFileTypeError,
    inspect_pdf,
)
from tests.conftest import create_image, create_pdf


def test_pdf_portrait_page_count_and_orientation(tmp_path: Path) -> None:
    pdf_path = create_pdf(tmp_path / "portrait_3p.pdf", pages=3, width=595.28, height=841.89)
    pages, orientation = inspect_pdf(pdf_path)
    assert pages == 3
    assert orientation == PageOrientation.PORTRAIT


def test_pdf_landscape_by_mediabox_and_by_rotate(tmp_path: Path) -> None:
    # Case 1: explicit landscape mediabox (842 x 595 pt)
    landscape_box = create_pdf(
        tmp_path / "landscape_box.pdf", pages=4, width=841.89, height=595.28
    )
    pages1, orient1 = inspect_pdf(landscape_box)
    assert pages1 == 4
    assert orient1 == PageOrientation.LANDSCAPE

    # Case 2: portrait mediabox rotated 90 degrees via /Rotate
    landscape_rot = create_pdf(
        tmp_path / "landscape_rot.pdf", pages=2, width=595.28, height=841.89, rotate=90
    )
    pages2, orient2 = inspect_pdf(landscape_rot)
    assert pages2 == 2
    assert orient2 == PageOrientation.LANDSCAPE


def test_jpg_portrait_to_a4_pdf(tmp_path: Path) -> None:
    jpg = create_image(tmp_path / "photo_portrait.jpg", size=(600, 900), img_format="JPEG")
    pipeline = DocumentPipeline(LimitsConfig())
    result = pipeline.process_file(
        jpg,
        output_dir=tmp_path / "converted",
        options=PrintOptions(paper="A4", copies=1, duplex=False, auto_rotate=True, fit=True),
        job_id=1,
    )
    assert result.converted_from_image is True
    assert result.page_count == 1
    assert result.orientation == PageOrientation.PORTRAIT
    assert result.pdf_path.is_file()

    reader = PdfReader(str(result.pdf_path))
    box = reader.pages[0].mediabox
    # Standard A4 portrait is ~595 x 842 pt
    assert 590 <= float(box.width) <= 600
    assert 835 <= float(box.height) <= 848


def test_jpg_landscape_auto_rotates_to_landscape_a4_pdf(tmp_path: Path) -> None:
    jpg = create_image(tmp_path / "photo_landscape.jpg", size=(1600, 900), img_format="JPEG")
    pipeline = DocumentPipeline(LimitsConfig())
    result = pipeline.process_file(
        jpg,
        output_dir=tmp_path / "converted",
        options=PrintOptions(paper="A4", copies=1, duplex=False, auto_rotate=True, fit=True),
        job_id=2,
    )
    assert result.converted_from_image is True
    assert result.page_count == 1
    assert result.orientation == PageOrientation.LANDSCAPE

    reader = PdfReader(str(result.pdf_path))
    box = reader.pages[0].mediabox
    # Standard A4 landscape is ~842 x 595 pt
    assert 835 <= float(box.width) <= 848
    assert 590 <= float(box.height) <= 600


def test_png_rgba_converts_cleanly_to_a4_pdf(tmp_path: Path) -> None:
    png = create_image(
        tmp_path / "diagram.png",
        size=(800, 1000),
        mode="RGBA",
        color=(0, 128, 255, 128),
        img_format="PNG",
    )
    pipeline = DocumentPipeline(LimitsConfig())
    result = pipeline.process_file(
        png,
        output_dir=tmp_path / "converted",
        options=PrintOptions(),
        job_id=3,
    )
    assert result.converted_from_image is True
    assert result.page_count == 1
    assert result.pdf_path.is_file()


def test_unsupported_zip_and_spoofed_pdf_rejected(tmp_path: Path) -> None:
    zip_path = tmp_path / "archive.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("hello.txt", "data")

    pipeline = DocumentPipeline(LimitsConfig())
    with pytest.raises(UnsupportedFileTypeError, match=r"\.zip"):
        pipeline.validate_extension("archive.zip")

    # Spoofed extension: zip content renamed to .pdf
    spoofed = tmp_path / "fake.pdf"
    spoofed.write_bytes(zip_path.read_bytes())
    with pytest.raises(UnsupportedFileTypeError, match=r"\.zip"):
        pipeline.process_file(
            spoofed,
            output_dir=tmp_path / "converted",
            options=PrintOptions(),
            job_id=4,
        )


def test_oversized_file_rejected_in_pipeline(tmp_path: Path) -> None:
    # Configure 1MB limit for fast test
    limits = LimitsConfig(max_file_size_mb=1)
    pipeline = DocumentPipeline(limits)
    big_pdf = tmp_path / "big.pdf"
    big_pdf.write_bytes(b"%PDF-1.4\n" + b"0" * (1024 * 1024 + 64))

    with pytest.raises(FileSizeExceededError, match="超过上限"):
        pipeline.process_file(
            big_pdf,
            output_dir=tmp_path / "converted",
            options=PrintOptions(),
            job_id=5,
        )


def test_corrupted_pdf_raises_invalid_document(tmp_path: Path) -> None:
    bad_pdf = tmp_path / "broken.pdf"
    bad_pdf.write_bytes(b"%PDF-1.4\nnot a valid pdf body")
    pipeline = DocumentPipeline(LimitsConfig())
    with pytest.raises(InvalidDocumentError):
        pipeline.process_file(
            bad_pdf,
            output_dir=tmp_path / "converted",
            options=PrintOptions(),
            job_id=6,
        )

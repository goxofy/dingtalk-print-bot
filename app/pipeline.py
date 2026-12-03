"""Format validation, PDF inspection, and image-to-A4 PDF conversion pipeline.

Designed with an extensible DocumentConverter interface so v2 can plug in
Word/Excel/PPT converters without changing orchestration logic.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from pathlib import Path
from typing import Optional

from PIL import Image, ImageOps
from pypdf import PdfReader

from app.config import DEFAULT_OFFICE_EXTENSIONS, LimitsConfig, WpsRemoteConfig
from app.downloader import detect_extension_from_bytes
from app.models import ConversionResult, PageOrientation, PrintOptions

# Standard A4 dimensions in millimeters and print DPI for image conversion
A4_WIDTH_MM = 210.0
A4_HEIGHT_MM = 297.0
IMAGE_PDF_DPI = 200
IMAGE_MARGIN_MM = 5.0

# Office formats packaged as ZIP containers (OOXML / ODF / modern WPS)
ZIP_CONTAINER_OFFICE_EXTENSIONS: frozenset[str] = frozenset(
    {".docx", ".xlsx", ".pptx", ".odt", ".ods", ".odp", ".wps", ".et", ".dps"}
)


class PipelineError(Exception):
    """Base error for document processing failures."""


class UnsupportedFileTypeError(PipelineError):
    """Raised when a file extension or detected format is not permitted."""


class FileSizeExceededError(PipelineError):
    """Raised when a file exceeds the configured byte limit."""


class InvalidDocumentError(PipelineError):
    """Raised when a PDF or image is unreadable or corrupted."""


class WpsConversionError(PipelineError):
    """Raised when remote WPS Office-to-PDF conversion fails or is disabled."""


class DocumentConverter(ABC):
    """Extensible converter interface (MVP: PDF & JPG/PNG; v2: Office docs)."""

    supported_extensions: tuple[str, ...] = ()

    @abstractmethod
    def process(
        self,
        source_path: Path,
        output_dir: Path,
        options: PrintOptions,
        *,
        job_id: int,
    ) -> ConversionResult:
        """Validate/convert source_path into a ready-to-print PDF."""


def inspect_pdf(pdf_path: Path) -> tuple[int, PageOrientation]:
    """Inspect a PDF file and return (page_count, overall_orientation).

    Takes each page's /Rotate attribute into account so rotated landscape pages
    are accurately identified as landscape.
    """
    try:
        reader = PdfReader(str(pdf_path))
        page_count = len(reader.pages)
    except Exception as exc:
        raise InvalidDocumentError(f"PDF 文件无法解析或已损坏: {exc}") from exc

    if page_count <= 0:
        raise InvalidDocumentError("PDF 文件不包含任何页面")

    orientations: set[PageOrientation] = set()
    for page in reader.pages:
        box = page.mediabox
        width = float(box.width)
        height = float(box.height)
        rotation = int(page.get("/Rotate", 0) or 0) % 360
        if rotation in (90, 270):
            width, height = height, width
        if width > height:
            orientations.add(PageOrientation.LANDSCAPE)
        else:
            orientations.add(PageOrientation.PORTRAIT)

    if len(orientations) == 1:
        overall = next(iter(orientations))
    elif len(orientations) > 1:
        overall = PageOrientation.MIXED
    else:
        overall = PageOrientation.UNKNOWN

    return page_count, overall


class PdfPassThroughConverter(DocumentConverter):
    """Validates and passes PDF files directly to the print channel."""

    supported_extensions = (".pdf",)

    def process(
        self,
        source_path: Path,
        output_dir: Path,
        options: PrintOptions,
        *,
        job_id: int,
    ) -> ConversionResult:
        page_count, orientation = inspect_pdf(source_path)
        return ConversionResult(
            pdf_path=source_path,
            page_count=page_count,
            orientation=orientation,
            converted_from_image=False,
            detected_ext=".pdf",
        )


def _mm_to_px(mm: float, dpi: int) -> int:
    return int(round(mm / 25.4 * dpi))


class ImageToA4PdfConverter(DocumentConverter):
    """Converts JPG/PNG images onto a centered A4 PDF page with fit & auto-rotate."""

    supported_extensions = (".jpg", ".jpeg", ".png")

    def process(
        self,
        source_path: Path,
        output_dir: Path,
        options: PrintOptions,
        *,
        job_id: int,
    ) -> ConversionResult:
        try:
            with Image.open(source_path) as raw_img:
                # Apply EXIF orientation tag (critical for mobile photos)
                img = ImageOps.exif_transpose(raw_img)
                img.load()
                if img.mode in ("RGBA", "LA") or (
                    img.mode == "P" and "transparency" in img.info
                ):
                    rgba = img.convert("RGBA")
                    bg = Image.new("RGB", rgba.size, (255, 255, 255))
                    bg.paste(rgba, mask=rgba.split()[-1])
                    rgb_img = bg
                elif img.mode != "RGB":
                    rgb_img = img.convert("RGB")
                else:
                    rgb_img = img.copy()
        except Exception as exc:
            raise InvalidDocumentError(f"图片无法读取或已损坏: {exc}") from exc

        is_landscape_img = rgb_img.width > rgb_img.height
        if options.auto_rotate and is_landscape_img:
            canvas_w_mm, canvas_h_mm = A4_HEIGHT_MM, A4_WIDTH_MM
            orientation = PageOrientation.LANDSCAPE
        else:
            canvas_w_mm, canvas_h_mm = A4_WIDTH_MM, A4_HEIGHT_MM
            orientation = PageOrientation.PORTRAIT

        canvas_w = _mm_to_px(canvas_w_mm, IMAGE_PDF_DPI)
        canvas_h = _mm_to_px(canvas_h_mm, IMAGE_PDF_DPI)
        margin_px = _mm_to_px(IMAGE_MARGIN_MM, IMAGE_PDF_DPI)
        usable_w = max(canvas_w - 2 * margin_px, 1)
        usable_h = max(canvas_h - 2 * margin_px, 1)

        if options.fit:
            scale = min(usable_w / rgb_img.width, usable_h / rgb_img.height)
            target_w = max(int(round(rgb_img.width * scale)), 1)
            target_h = max(int(round(rgb_img.height * scale)), 1)
            resized = rgb_img.resize((target_w, target_h), Image.Resampling.LANCZOS)
        else:
            resized = rgb_img
            target_w, target_h = resized.size

        page_canvas = Image.new("RGB", (canvas_w, canvas_h), (255, 255, 255))
        offset_x = (canvas_w - target_w) // 2
        offset_y = (canvas_h - target_h) // 2
        page_canvas.paste(resized, (offset_x, offset_y))

        job_out_dir = output_dir / f"job_{job_id}"
        job_out_dir.mkdir(parents=True, exist_ok=True)
        out_pdf = job_out_dir / f"{source_path.stem}_a4.pdf"

        page_canvas.save(
            out_pdf,
            format="PDF",
            resolution=float(IMAGE_PDF_DPI),
        )

        # Verify generated PDF via pypdf
        page_count, verified_orientation = inspect_pdf(out_pdf)
        detected_ext = source_path.suffix.lower() or ".jpg"
        return ConversionResult(
            pdf_path=out_pdf,
            page_count=page_count,
            orientation=verified_orientation if verified_orientation != PageOrientation.UNKNOWN else orientation,
            converted_from_image=True,
            detected_ext=detected_ext,
        )


class DocumentPipeline:
    """Coordinates file validation and converter dispatch."""

    def __init__(
        self,
        limits: LimitsConfig,
        *,
        wps_remote: Optional[WpsRemoteConfig] = None,
        wps_converter: Optional[DocumentConverter] = None,
    ) -> None:
        self.limits = limits
        self.wps_remote = wps_remote if wps_remote is not None else WpsRemoteConfig()
        self._converters: dict[str, DocumentConverter] = {}
        self.register_converter(PdfPassThroughConverter())
        self.register_converter(ImageToA4PdfConverter())
        if wps_converter is not None:
            self.register_converter(wps_converter)
        else:
            from app.wps_converter import WpsRemoteConverter

            self.register_converter(WpsRemoteConverter(self.wps_remote))

    def register_converter(self, converter: DocumentConverter) -> None:
        """Register a converter for its supported extensions."""
        for ext in converter.supported_extensions:
            self._converters[ext.lower()] = converter

    def validate_extension(self, file_name: str) -> str:
        """Validate filename extension against allowed_extensions.

        Returns normalized lowercase extension (or '' if filename has no extension,
        such as DingTalk picture messages prior to download).
        """
        ext = Path(file_name).suffix.lower()
        if not ext:
            return ""
        if ext in DEFAULT_OFFICE_EXTENSIONS and not self.wps_remote.enabled:
            raise WpsConversionError("未启用 Office 转换")
        if ext not in self.limits.allowed_extensions:
            allowed_str = ", ".join(self.limits.allowed_extensions)
            raise UnsupportedFileTypeError(
                f"不支持的文件类型「{ext}」，当前仅支持：{allowed_str}"
            )
        return ext

    def process_file(
        self,
        source_path: Path,
        output_dir: Path,
        options: PrintOptions,
        *,
        job_id: int,
    ) -> ConversionResult:
        """Validate size & actual file format, then convert/inspect to ready PDF."""
        if not source_path.is_file():
            raise InvalidDocumentError(f"待处理文件不存在: {source_path}")

        size = source_path.stat().st_size
        if size <= 0:
            raise InvalidDocumentError("文件内容为空（0 字节）")
        if size > self.limits.max_file_size_bytes:
            raise FileSizeExceededError(
                f"文件大小 {size / (1024 * 1024):.2f}MB 超过上限 "
                f"{self.limits.max_file_size_mb}MB"
            )

        with source_path.open("rb") as fh:
            header = fh.read(16)
        magic_ext = detect_extension_from_bytes(header)
        declared_ext = source_path.suffix.lower()

        if declared_ext in DEFAULT_OFFICE_EXTENSIONS and not self.wps_remote.enabled:
            raise WpsConversionError("未启用 Office 转换")

        effective_ext = declared_ext or magic_ext
        if not effective_ext or effective_ext not in self.limits.allowed_extensions:
            allowed_str = ", ".join(self.limits.allowed_extensions)
            shown = effective_ext or "未知格式"
            raise UnsupportedFileTypeError(
                f"不支持的文件类型「{shown}」，当前仅支持：{allowed_str}"
            )

        # Reject spoofed extensions (e.g. a .zip renamed to .pdf), while allowing
        # Office formats that are legitimately ZIP-based containers (docx/xlsx/pptx/etc.).
        is_expected_zip_container = (
            magic_ext == ".zip" and declared_ext in ZIP_CONTAINER_OFFICE_EXTENSIONS
        )
        if (
            magic_ext
            and not is_expected_zip_container
            and magic_ext not in self.limits.allowed_extensions
        ):
            allowed_str = ", ".join(self.limits.allowed_extensions)
            raise UnsupportedFileTypeError(
                f"文件实际格式为「{magic_ext}」（非允许类型），当前仅支持：{allowed_str}"
            )

        converter = self._converters.get(effective_ext)
        if converter is None:
            raise UnsupportedFileTypeError(
                f"暂未启用「{effective_ext}」格式的转换器"
            )

        return converter.process(
            source_path=source_path,
            output_dir=output_dir,
            options=options,
            job_id=job_id,
        )

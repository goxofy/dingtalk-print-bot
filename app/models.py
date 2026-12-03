"""Core domain models and state machine definitions for DingTalk Print Bot (v3)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Optional


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).isoformat()


class JobStatus(str, Enum):
    """Print job lifecycle states (v3.1 two-step selection/confirmation + manual duplex)."""

    RECEIVED = "received"
    DOWNLOADED = "downloaded"
    CONVERTED = "converted"
    AWAITING_SELECTION = "awaiting_selection"
    AWAITING_CONFIRM = "awaiting_confirm"
    QUEUED = "queued"
    PRINTING = "printing"
    AWAITING_FLIP = "awaiting_flip"
    DONE = "done"
    FAILED = "failed"
    CANCELLED = "cancelled"
    EXPIRED = "expired"


class PageOrientation(str, Enum):
    """Detected page orientation of a document."""

    PORTRAIT = "portrait"
    LANDSCAPE = "landscape"
    MIXED = "mixed"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class PrinterConfig:
    """Mapping from logical printer id (e.g. '1') to display_name, OS system_name, capabilities, and per-printer defaults."""

    printer_id: str
    system_name: str
    display_name: str = ""
    driver: str = ""
    ppd_path: str = ""
    supports_color: bool = False
    duplex: str = "none"  # "auto" | "manual" | "none"
    default_color: str = "bw"  # "bw" | "color"
    default_duplex: str = "simplex"  # "simplex" | "duplex"

    def __post_init__(self) -> None:
        if not str(self.display_name or "").strip():
            object.__setattr__(self, "display_name", f"{self.printer_id} 号机")
        else:
            object.__setattr__(self, "display_name", str(self.display_name).strip())
        object.__setattr__(self, "driver", str(self.driver or "").strip().lower())
        object.__setattr__(self, "ppd_path", str(self.ppd_path or "").strip())
        object.__setattr__(self, "supports_color", bool(self.supports_color))
        norm_duplex = str(self.duplex or "none").strip().lower()
        if norm_duplex not in {"auto", "manual", "none"}:
            norm_duplex = "none"
        object.__setattr__(self, "duplex", norm_duplex)
        norm_def_color = str(self.default_color or "bw").strip().lower()
        if norm_def_color not in {"bw", "color"}:
            norm_def_color = "bw"
        object.__setattr__(self, "default_color", norm_def_color)
        norm_def_duplex = str(self.default_duplex or "simplex").strip().lower()
        if norm_def_duplex not in {"simplex", "duplex"}:
            norm_def_duplex = "simplex"
        object.__setattr__(self, "default_duplex", norm_def_duplex)

    @property
    def is_default_display_name(self) -> bool:
        return self.display_name == f"{self.printer_id} 号机"

    def format_queue_target(self) -> str:
        """Format printer name for user-facing queue receipt text."""
        if self.is_default_display_name:
            return f" {self.display_name}"
        return f"『{self.display_name}』"


@dataclass(frozen=True)
class PrintOptions:
    """Printing parameters passed to printer backends."""

    paper: str = "A4"
    copies: int = 1
    duplex: bool = False
    auto_rotate: bool = True
    fit: bool = True
    color_mode: Optional[str] = None  # None | "bw" | "color"
    page_set: Optional[str] = None  # None | "odd" | "even"


@dataclass(frozen=True)
class IncomingFileMessage:
    """Normalized incoming single-chat file/image message."""

    msg_id: str
    sender_staff_id: str
    sender_nick: str
    conversation_type: str  # "1" = single chat, "2" = group chat
    msg_type: str  # "file" or "picture"
    file_name: str
    download_code: str
    printer_id: Optional[str] = None
    file_size_hint: Optional[int] = None
    raw_local_path: Optional[Path] = None  # Used only in local simulation mode


@dataclass(frozen=True)
class CardCallbackEvent:
    """Normalized interactive card button click callback event."""

    clicker_staff_id: str
    out_track_id: str
    action: str
    job_id: Optional[int] = None


@dataclass(frozen=True)
class ConversionResult:
    """Output from the format validation and conversion pipeline."""

    pdf_path: Path
    page_count: int
    orientation: PageOrientation
    converted_from_image: bool
    detected_ext: str


@dataclass(frozen=True)
class PrintResult:
    """Result returned by a PrinterBackend after submitting a PDF."""

    backend: str
    printer_id: str
    printer_name: str
    pdf_path: str
    submitted_at: str
    command: list[str] = field(default_factory=list)
    record_path: Optional[str] = None
    external_job_id: Optional[str] = None


@dataclass
class PrintJob:
    """Persistent print job stored in SQLite."""

    id: Optional[int]
    msg_id: str
    sender_staff_id: str
    file_name: str
    file_ext: str
    file_size: int
    page_count: int
    orientation: str
    printer_id: str
    printer_name: str
    status: JobStatus
    download_code: str = ""
    source_path: Optional[str] = None
    converted_path: Optional[str] = None
    error_message: Optional[str] = None
    backend_record_path: Optional[str] = None
    card_out_track_id: Optional[str] = None
    selection_expires_at: Optional[str] = None
    queued_at: Optional[str] = None
    # v3 print option & manual duplex fields (defaults: bw + duplex)
    color_mode: str = "bw"
    duplex: str = "duplex"
    effective_color: str = "bw"
    color_fallback: bool = False
    duplex_phase: str = "none"
    flip_remind_at: Optional[str] = None
    flip_expires_at: Optional[str] = None
    flip_reminded: bool = False
    created_at: str = field(default_factory=utc_now_iso)
    updated_at: str = field(default_factory=utc_now_iso)
    completed_at: Optional[str] = None
    cleanup_at: Optional[str] = None
    cleaned_up: bool = False

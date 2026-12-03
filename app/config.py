"""Configuration loader combining YAML settings with environment/.env secrets."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping, Optional

import yaml
from dotenv import load_dotenv

from app.models import PrinterConfig, PrintOptions


@dataclass(frozen=True)
class DingTalkCredentials:
    """Sensitive DingTalk credentials loaded exclusively from environment/.env."""

    client_id: str = ""
    client_secret: str = ""
    robot_code: str = ""

    def is_complete(self) -> bool:
        return bool(self.client_id and self.client_secret and self.robot_code)


@dataclass(frozen=True)
class RetentionConfig:
    """Local file deletion policies after job completion."""

    success_delete_seconds: int = 600  # 10 minutes
    failed_delete_seconds: int = 86400  # 24 hours
    cleanup_interval_seconds: int = 60


DEFAULT_OFFICE_EXTENSIONS: tuple[str, ...] = (
    ".doc",
    ".docx",
    ".xls",
    ".xlsx",
    ".ppt",
    ".pptx",
    ".wps",
    ".et",
    ".dps",
    ".rtf",
    ".odt",
    ".ods",
    ".odp",
)

DEFAULT_ALLOWED_EXTENSIONS: tuple[str, ...] = (
    ".pdf",
    ".jpg",
    ".jpeg",
    ".png",
    *DEFAULT_OFFICE_EXTENSIONS,
)


def _parse_bool(value: object, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _clamp_int(value: object, default: int, minimum: int, maximum: int) -> int:
    try:
        num = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, num))


@dataclass(frozen=True)
class LimitsConfig:
    """File type and size validation limits."""

    max_file_size_mb: int = 50
    allowed_extensions: tuple[str, ...] = DEFAULT_ALLOWED_EXTENSIONS

    @property
    def max_file_size_bytes(self) -> int:
        return self.max_file_size_mb * 1024 * 1024


@dataclass(frozen=True)
class WpsRemoteConfig:
    """Enterprise WPS remote document conversion service settings (self-hosted)."""

    enabled: bool = True
    base_url: str = "https://wps.example.com"
    upload_path: str = "/web-preview/api/upload"
    convert_path: str = "/web-preview/api/convert"
    download_path: str = "/web-preview/api/download/{download}"
    timeout_sec: int = 120
    verify_tls: bool = True
    file_field: str = "file"
    target_format: str = "pdf"

    def __post_init__(self) -> None:
        object.__setattr__(self, "enabled", _parse_bool(self.enabled, True))
        object.__setattr__(self, "base_url", str(self.base_url or "").strip().rstrip("/"))
        object.__setattr__(
            self,
            "upload_path",
            str(self.upload_path or "/web-preview/api/upload").strip() or "/web-preview/api/upload",
        )
        object.__setattr__(
            self,
            "convert_path",
            str(self.convert_path or "/web-preview/api/convert").strip() or "/web-preview/api/convert",
        )
        object.__setattr__(
            self,
            "download_path",
            str(self.download_path or "/web-preview/api/download/{download}").strip()
            or "/web-preview/api/download/{download}",
        )
        object.__setattr__(self, "timeout_sec", _clamp_int(self.timeout_sec, 120, 5, 600))
        object.__setattr__(self, "verify_tls", _parse_bool(self.verify_tls, True))
        object.__setattr__(self, "file_field", str(self.file_field or "file").strip() or "file")
        object.__setattr__(self, "target_format", str(self.target_format or "pdf").strip() or "pdf")


@dataclass(frozen=True)
class SumatraConfig:
    """Windows SumatraPDF portable backend settings."""

    executable_path: str = "SumatraPDF.exe"
    timeout_seconds: int = 60


@dataclass(frozen=True)
class CupsConfig:
    """macOS/Linux CUPS lp backend settings (including optional local brlaser raster pipeline)."""

    lp_command: str = "lp"
    timeout_seconds: int = 60
    brlaser_filter_path: str = ""
    brlaser_ppd_path: str = ""
    cgpdftoraster_path: str = "/usr/libexec/cups/filter/cgpdftoraster"


@dataclass(frozen=True)
class CardConfig:
    """Interactive printer-selection card configuration."""

    enabled: bool = True
    template_id: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "enabled", _parse_bool(self.enabled, True))
        object.__setattr__(self, "template_id", str(self.template_id or "").strip())

    @property
    def has_template(self) -> bool:
        return bool(self.template_id)


@dataclass(frozen=True)
class AppConfig:
    """Top-level application configuration."""

    backend: str
    work_dir: Path
    printers: dict[str, PrinterConfig]
    default_printer: str
    print_defaults: PrintOptions
    limits: LimitsConfig
    retention: RetentionConfig
    allowed_staff_ids: frozenset[str]
    sumatra: SumatraConfig = field(default_factory=SumatraConfig)
    cups: CupsConfig = field(default_factory=CupsConfig)
    wps_remote: WpsRemoteConfig = field(default_factory=WpsRemoteConfig)
    card: CardConfig = field(default_factory=CardConfig)
    selection_timeout_sec: int = 300
    flip_remind_sec: int = 600
    flip_timeout_sec: int = 1800
    credentials: DingTalkCredentials = field(default_factory=DingTalkCredentials)

    @property
    def db_path(self) -> Path:
        return self.work_dir / "jobs.db"

    @property
    def downloads_dir(self) -> Path:
        return self.work_dir / "downloads"

    @property
    def converted_dir(self) -> Path:
        return self.work_dir / "converted"

    @property
    def mock_prints_dir(self) -> Path:
        return self.work_dir / "mock_prints"

    @property
    def logs_dir(self) -> Path:
        return self.work_dir / "logs"

    def ensure_directories(self) -> None:
        for directory in (
            self.work_dir,
            self.downloads_dir,
            self.converted_dir,
            self.mock_prints_dir,
            self.logs_dir,
        ):
            directory.mkdir(parents=True, exist_ok=True)

    def get_printer(self, printer_id: Optional[str] = None) -> PrinterConfig:
        target_id = str(printer_id or self.default_printer)
        if target_id not in self.printers:
            raise ValueError(f"未找到编号为 {target_id} 的打印机配置")
        return self.printers[target_id]


def _parse_staff_ids(raw: str) -> list[str]:
    normalized = raw.replace("，", ",")
    return [item.strip() for item in normalized.split(",") if item.strip()]


def load_config(
    config_path: str | Path | None = None,
    env_file: str | Path | None = None,
    env: Optional[Mapping[str, str]] = None,
) -> AppConfig:
    """Load application configuration from YAML file and environment/.env.

    AppSecret / ClientSecret is NEVER read from YAML; it is strictly loaded from
    environment variables or local .env file.
    """
    if env is None:
        if env_file is not None:
            load_dotenv(dotenv_path=Path(env_file), override=False)
        else:
            default_env = Path(".env")
            if default_env.exists():
                load_dotenv(dotenv_path=default_env, override=False)
        environ: Mapping[str, str] = os.environ
    else:
        environ = env

    resolved_config_path = Path(
        config_path or environ.get("PRINT_BOT_CONFIG", "config.yaml")
    )
    if not resolved_config_path.exists():
        raise FileNotFoundError(
            f"配置文件不存在: {resolved_config_path}（可从 config.example.yaml 复制）"
        )

    with resolved_config_path.open("r", encoding="utf-8") as fh:
        raw = yaml.safe_load(fh) or {}

    if not isinstance(raw, dict):
        raise ValueError("配置文件根节点必须是 YAML 映射对象")

    backend = str(raw.get("backend", "mock")).strip().lower()
    if backend not in {"mock", "sumatra", "cups"}:
        raise ValueError(f"不支持的打印后端: {backend}，可选值为 mock / sumatra / cups")

    work_dir_raw = Path(raw.get("work_dir", "./work"))
    if not work_dir_raw.is_absolute():
        work_dir = (resolved_config_path.parent / work_dir_raw).resolve()
    else:
        work_dir = work_dir_raw

    raw_printers = raw.get("printers") or {}
    if not isinstance(raw_printers, dict) or not raw_printers:
        raise ValueError("配置文件必须至少定义一台打印机（printers）")

    printers: dict[str, PrinterConfig] = {}
    for pid, entry in raw_printers.items():
        pid_str = str(pid).strip()
        if not pid_str:
            raise ValueError("打印机编号不能为空")
        if isinstance(entry, dict):
            sys_name = str(entry.get("system_name") or "").strip()
            disp_name = str(entry.get("display_name") or "").strip()
            driver = str(entry.get("driver") or "").strip().lower()
            ppd_raw = str(entry.get("ppd_path") or "").strip()
            if ppd_raw and not Path(ppd_raw).is_absolute():
                ppd_raw = str((resolved_config_path.parent / ppd_raw).resolve())
            supports_color = _parse_bool(entry.get("supports_color"), False)
            duplex_cap = str(entry.get("duplex") or "none").strip().lower()
            if duplex_cap not in {"auto", "manual", "none"}:
                raise ValueError(
                    f"打印机 {pid_str} 的 duplex 配置无效: {duplex_cap}（可选 auto / manual / none）"
                )
            default_color = str(entry.get("default_color") or "bw").strip().lower()
            if default_color not in {"bw", "color"}:
                raise ValueError(
                    f"打印机 {pid_str} 的 default_color 配置无效: {default_color}（可选 bw / color）"
                )
            default_duplex = str(entry.get("default_duplex") or "simplex").strip().lower()
            if default_duplex not in {"simplex", "duplex"}:
                raise ValueError(
                    f"打印机 {pid_str} 的 default_duplex 配置无效: {default_duplex}（可选 simplex / duplex）"
                )
            if not sys_name:
                raise ValueError(f"打印机 {pid_str} 缺少 system_name 配置")
            printers[pid_str] = PrinterConfig(
                printer_id=pid_str,
                system_name=sys_name,
                display_name=disp_name,
                driver=driver,
                ppd_path=ppd_raw,
                supports_color=supports_color,
                duplex=duplex_cap,
                default_color=default_color,
                default_duplex=default_duplex,
            )
        else:
            name_str = str(entry or "").strip()
            if not name_str:
                raise ValueError("打印机编号与系统名称不能为空")
            printers[pid_str] = PrinterConfig(
                printer_id=pid_str,
                system_name=name_str,
            )

    default_printer = str(raw.get("default_printer", "1")).strip()
    if default_printer not in printers:
        raise ValueError(
            f"默认打印机编号 {default_printer} 未在 printers 列表中定义"
        )

    raw_defaults = raw.get("print_defaults") or {}
    print_defaults = PrintOptions(
        paper=str(raw_defaults.get("paper", "A4")).strip(),
        copies=int(raw_defaults.get("copies", 1)),
        duplex=bool(raw_defaults.get("duplex", False)),
        auto_rotate=bool(raw_defaults.get("auto_rotate", True)),
        fit=bool(raw_defaults.get("fit", True)),
    )
    if print_defaults.copies < 1:
        raise ValueError("默认打印份数 copies 必须 >= 1")

    raw_limits = raw.get("limits") or {}
    raw_exts = raw_limits.get("allowed_extensions") or list(DEFAULT_ALLOWED_EXTENSIONS)
    normalized_exts = tuple(
        ext.lower() if ext.startswith(".") else f".{ext.lower()}"
        for ext in raw_exts
    )
    max_file_size_mb = int(raw_limits.get("max_file_size_mb", 50))
    if max_file_size_mb <= 0:
        raise ValueError("max_file_size_mb 必须大于 0")
    limits = LimitsConfig(
        max_file_size_mb=max_file_size_mb,
        allowed_extensions=normalized_exts,
    )

    raw_retention = raw.get("retention") or {}
    retention = RetentionConfig(
        success_delete_seconds=int(raw_retention.get("success_delete_seconds", 600)),
        failed_delete_seconds=int(raw_retention.get("failed_delete_seconds", 86400)),
        cleanup_interval_seconds=int(
            raw_retention.get("cleanup_interval_seconds", 60)
        ),
    )

    env_staff_raw = environ.get("ALLOWED_STAFF_IDS", "").strip()
    if env_staff_raw:
        staff_list = _parse_staff_ids(env_staff_raw)
    else:
        raw_sec = raw.get("security") or {}
        staff_list = [str(s).strip() for s in (raw_sec.get("allowed_staff_ids") or []) if str(s).strip()]

    raw_sumatra = raw.get("sumatra") or {}
    sumatra = SumatraConfig(
        executable_path=str(raw_sumatra.get("executable_path", "SumatraPDF.exe")),
        timeout_seconds=int(raw_sumatra.get("timeout_seconds", 60)),
    )

    raw_cups = raw.get("cups") or {}
    brlaser_filter_raw = str(
        raw_cups.get("brlaser_filter_path", "./tools/brlaser/rastertobrlaser")
    ).strip()
    if brlaser_filter_raw and not Path(brlaser_filter_raw).is_absolute():
        brlaser_filter_raw = str(
            (resolved_config_path.parent / brlaser_filter_raw).resolve()
        )
    brlaser_ppd_raw = str(
        raw_cups.get("brlaser_ppd_path", "./tools/brlaser/br1600.ppd")
    ).strip()
    if brlaser_ppd_raw and not Path(brlaser_ppd_raw).is_absolute():
        brlaser_ppd_raw = str(
            (resolved_config_path.parent / brlaser_ppd_raw).resolve()
        )
    cups = CupsConfig(
        lp_command=str(raw_cups.get("lp_command", "lp")),
        timeout_seconds=int(raw_cups.get("timeout_seconds", 60)),
        brlaser_filter_path=brlaser_filter_raw,
        brlaser_ppd_path=brlaser_ppd_raw,
        cgpdftoraster_path=str(
            raw_cups.get(
                "cgpdftoraster_path",
                "/usr/libexec/cups/filter/cgpdftoraster",
            )
        ).strip(),
    )

    raw_wps = raw.get("wps_remote") or {}
    if not isinstance(raw_wps, dict):
        raise ValueError("wps_remote 配置段必须是 YAML 映射对象")
    wps_remote = WpsRemoteConfig(
        enabled=_parse_bool(raw_wps.get("enabled"), True),
        base_url=str(raw_wps.get("base_url", "https://wps.example.com")),
        upload_path=str(raw_wps.get("upload_path", "/web-preview/api/upload")),
        convert_path=str(raw_wps.get("convert_path", "/web-preview/api/convert")),
        download_path=str(
            raw_wps.get("download_path", "/web-preview/api/download/{download}")
        ),
        timeout_sec=_clamp_int(raw_wps.get("timeout_sec"), 120, 5, 600),
        verify_tls=_parse_bool(raw_wps.get("verify_tls"), True),
        file_field=str(raw_wps.get("file_field", "file")),
        target_format=str(raw_wps.get("target_format", "pdf")),
    )

    raw_card = raw.get("card") or {}
    if not isinstance(raw_card, dict):
        raise ValueError("card 配置段必须是 YAML 映射对象")
    env_template_id = environ.get("DINGTALK_CARD_TEMPLATE_ID", "").strip()
    yaml_template_id = str(raw_card.get("template_id") or "").strip()
    card = CardConfig(
        enabled=_parse_bool(raw_card.get("enabled"), True),
        template_id=env_template_id or yaml_template_id,
    )

    raw_sel_timeout = raw.get("selection_timeout_sec")
    if raw_sel_timeout is None:
        raw_sel_timeout = raw_card.get("selection_timeout_sec", 300)
    selection_timeout_sec = _clamp_int(raw_sel_timeout, 300, 1, 86400)

    flip_remind_sec = _clamp_int(raw.get("flip_remind_sec"), 600, 1, 86400)
    flip_timeout_sec = _clamp_int(raw.get("flip_timeout_sec"), 1800, 1, 86400)

    credentials = DingTalkCredentials(
        client_id=environ.get("DINGTALK_CLIENT_ID", "").strip(),
        client_secret=environ.get("DINGTALK_CLIENT_SECRET", "").strip(),
        robot_code=environ.get("DINGTALK_ROBOT_CODE", "").strip(),
    )

    return AppConfig(
        backend=backend,
        work_dir=work_dir,
        printers=printers,
        default_printer=default_printer,
        print_defaults=print_defaults,
        limits=limits,
        retention=retention,
        allowed_staff_ids=frozenset(staff_list),
        sumatra=sumatra,
        cups=cups,
        wps_remote=wps_remote,
        card=card,
        selection_timeout_sec=selection_timeout_sec,
        flip_remind_sec=flip_remind_sec,
        flip_timeout_sec=flip_timeout_sec,
        credentials=credentials,
    )

"""Interactive DingTalk printer-selection card builder, parser, and messengers.

SDK evaluation note (dingtalk-stream 0.24.3):
  Built-in card templates (MarkdownButtonCardInstance, etc.) only support URL jump
  buttons (`msgButtons` with url/iosUrl) and cannot deliver interactive Stream action
  callbacks (`/v1.0/card/instances/callback`). Therefore v2 uses a custom template
  created on DingTalk Card Builder (https://card.dingtalk.com) with template ID
  configured via `DINGTALK_CARD_TEMPLATE_ID` (or `card.template_id` in YAML).
  See CARD-SETUP.md for the 5-minute setup guide.
"""

from __future__ import annotations

import json
import logging
import uuid
from abc import ABC, abstractmethod
from typing import Any, Callable, Mapping, Optional

import httpx

from app.models import CardCallbackEvent, PrinterConfig, PrintJob

logger = logging.getLogger("dingtalk_print_bot.cards")

DINGTALK_API_BASE = "https://api.dingtalk.com"


class CardError(Exception):
    """Raised when sending or updating a DingTalk interactive card fails."""


def generate_out_track_id(job_id: int) -> str:
    """Generate a unique card instance outTrackId tied to job_id."""
    return f"print_job_{job_id}_{uuid.uuid4().hex[:12]}"


def format_file_size(size_bytes: int) -> str:
    """Human-readable file size string."""
    if size_bytes < 1024:
        return f"{max(size_bytes, 0)} B"
    if size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.1f} KB"
    return f"{size_bytes / (1024 * 1024):.2f} MB"


def _clean_card_text(text: str) -> str:
    """Strip leading/trailing whitespace and drop blank lines while preserving internal single newlines."""
    if not text:
        return ""
    lines = [line.strip() for line in str(text).strip().splitlines() if line.strip()]
    return "\n".join(lines)


def _build_body_markdown(job: PrintJob) -> str:
    """Format card body markdown (file name, page count if known, file size) with no blank lines."""
    clean_name = _clean_card_text(job.file_name)
    lines = [f"**文件**：{clean_name}"]
    if job.page_count and job.page_count > 0:
        lines.append(f"**页数**：{job.page_count} 页")
    if job.file_size and job.file_size > 0:
        lines.append(f"**大小**：{format_file_size(job.file_size)}")
    return _clean_card_text("\n".join(lines))


def _sort_printer_configs(
    printers: Mapping[str, PrinterConfig],
) -> list[PrinterConfig]:
    """Deterministic ordering for printers (numeric IDs ascending first, then lexicographical)."""

    def _sort_key(item: tuple[str, PrinterConfig]) -> tuple[int, int, str]:
        pid = item[0]
        if pid.isdigit():
            return (0, int(pid), pid)
        return (1, 0, pid)

    return [cfg for _, cfg in sorted(printers.items(), key=_sort_key)]


def build_printer_buttons(
    printers: Mapping[str, PrinterConfig],
) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    """Dynamically build printer selection buttons (N printers + 1 cancel button).

    Never hardcodes the number or names of printers; strictly derives buttons from
    config.printers so adding/removing a printer only requires editing config.yaml.
    """
    ordered = _sort_printer_configs(printers)
    printer_buttons: list[dict[str, str]] = [
        {
            "text": p.display_name,
            "action": f"print_to:{p.printer_id}",
            "printer_id": p.printer_id,
            "kind": "printer",
        }
        for p in ordered
    ]
    cancel_button = {
        "text": "取消打印",
        "action": "cancel",
        "kind": "cancel",
    }
    return printer_buttons, [*printer_buttons, cancel_button]


def _dynamic_button_params(
    printers: Mapping[str, PrinterConfig],
    *,
    show_buttons: bool,
) -> dict[str, str]:
    printer_buttons, all_buttons = build_printer_buttons(printers)
    active_printer_buttons = printer_buttons if show_buttons else []
    active_all_buttons = all_buttons if show_buttons else []

    params: dict[str, str] = {
        "printer_count": str(len(printer_buttons)),
        "printer_buttons_json": json.dumps(active_printer_buttons, ensure_ascii=False),
        "buttons_json": json.dumps(active_all_buttons, ensure_ascii=False),
        # Standard DingTalk Card Builder structured payload for loop/list containers
        "sys_full_json_obj": json.dumps(
            {
                "printerButtons": active_printer_buttons,
                "buttons": active_all_buttons,
            },
            ensure_ascii=False,
        ),
        "btn_cancel_text": "取消打印",
        "btn_cancel_action": "cancel",
    }

    # Also expose dynamic 1-indexed slot variables for static-slot templates
    for idx, btn in enumerate(printer_buttons, start=1):
        params[f"btn{idx}_text"] = btn["text"]
        params[f"btn{idx}_action"] = btn["action"]
        params[f"btn{idx}_printer_id"] = btn["printer_id"]
        params[f"btn{idx}_visible"] = "true" if show_buttons else "false"

    return params


def format_options_text(color_mode: str, duplex: str) -> str:
    """Format current user-selected print options line for selection card."""
    color_label = "彩色" if color_mode == "color" else "黑白"
    duplex_label = "双面" if duplex == "duplex" else "单面"
    return f"当前选择：{color_label} · {duplex_label}"


def _duplex_button_label_for_printer(printer: Optional[PrinterConfig]) -> str:
    """Return Step 2 duplex button base label adapted to printer duplex capability."""
    if printer is None:
        return "双面"
    if printer.duplex == "auto":
        return "自动双面"
    if printer.duplex == "manual":
        return "手动双面"
    return "双面"


def _v3_option_and_control_params(
    *,
    color_mode: str,
    duplex: str,
    show_printers: bool,
    show_options: bool,
    show_confirm: bool,
    show_back: bool,
    show_continue: bool,
    show_cancel: bool,
    show_color_option: Optional[bool] = None,
    duplex_label: str = "双面",
    options_text_override: Optional[str] = None,
) -> dict[str, str]:
    opt_vis = "true" if show_options else "false"
    color_opt_vis = (
        "true"
        if (show_options if show_color_option is None else (show_options and show_color_option))
        else "false"
    )
    confirm_vis = "true" if show_confirm else "false"
    back_vis = "true" if show_back else "false"
    cont_vis = "true" if show_continue else "false"
    cancel_vis = "true" if show_cancel else "false"
    grp_printers_vis = "true" if show_printers else "false"
    grp_actions_vis = (
        "true"
        if (show_confirm or show_back or show_continue or show_cancel)
        else "false"
    )
    is_color = color_mode == "color"
    is_duplex = duplex == "duplex"
    options_text = _clean_card_text(
        options_text_override
        if options_text_override is not None
        else format_options_text(color_mode, duplex)
    )
    return {
        "options_text": options_text,
        "grp_color_visible": opt_vis,
        "grp_duplex_visible": opt_vis,
        "grp_printers_visible": grp_printers_vis,
        "grp_actions_visible": grp_actions_vis,
        "btn_color_bw_text": "黑白" if is_color else "✓ 黑白",
        "btn_color_bw_action": "set_color:bw",
        "btn_color_bw_visible": opt_vis,
        "btn_color_color_text": "✓ 彩色" if is_color else "彩色",
        "btn_color_color_action": "set_color:color",
        "btn_color_color_visible": color_opt_vis,
        "btn_duplex_simplex_text": "单面" if is_duplex else "✓ 单面",
        "btn_duplex_simplex_action": "set_duplex:simplex",
        "btn_duplex_simplex_visible": opt_vis,
        "btn_duplex_duplex_text": f"✓ {duplex_label}" if is_duplex else duplex_label,
        "btn_duplex_duplex_action": "set_duplex:duplex",
        "btn_duplex_duplex_visible": opt_vis,
        "btn_confirm_text": "确认打印",
        "btn_confirm_action": "confirm_print",
        "btn_confirm_visible": confirm_vis,
        "btn_back_text": "返回重选",
        "btn_back_action": "back_to_printers",
        "btn_back_visible": back_vis,
        "btn_continue_text": "继续打偶数页",
        "btn_continue_action": "manual_duplex_continue",
        "btn_continue_visible": cont_vis,
        "btn_cancel_visible": cancel_vis,
    }


DEFAULT_AWAITING_FLIP_STATUS_TEXT = (
    "奇数页已提交，请将纸翻面放回纸盒后点「继续打偶数页」（30 分钟内有效）"
)


def build_selection_card_params(
    job: PrintJob,
    printers: Mapping[str, PrinterConfig],
    *,
    timeout_sec: int = 300,
) -> dict[str, str]:
    """Build cardParamMap for Step 1 (AWAITING_SELECTION): only printer buttons + cancel visible.

    v3.4: merges guidance line into status_text line 2; keeps options_text='' for backward compatibility.
    """
    minutes = max(1, round(timeout_sec / 60)) if timeout_sec >= 60 else 0
    timeout_hint = f"{minutes} 分钟内有效" if minutes else f"{timeout_sec} 秒内有效"
    body = _build_body_markdown(job)
    status_text = _clean_card_text(
        f"请选择打印目标（{timeout_hint}）\n先选择打印机，下一步确认打印选项"
    )
    params = {
        "flowStatus": "3",
        "title": "选择打印机",
        "file_name": _clean_card_text(job.file_name),
        "page_info": f"{job.page_count} 页" if job.page_count and job.page_count > 0 else "",
        "file_size": format_file_size(job.file_size) if job.file_size > 0 else "",
        "body": body,
        "content": body,
        "status_text": status_text,
        "show_buttons": "true",
        "job_id": str(job.id or ""),
    }
    params.update(_dynamic_button_params(printers, show_buttons=True))
    params.update(
        _v3_option_and_control_params(
            color_mode=job.color_mode,
            duplex=job.duplex,
            show_printers=True,
            show_options=False,
            show_confirm=False,
            show_back=False,
            show_continue=False,
            show_cancel=True,
            options_text_override="",
        )
    )
    return params


def build_confirm_card_params(
    job: PrintJob,
    printers: Mapping[str, PrinterConfig],
    printer: PrinterConfig,
) -> dict[str, str]:
    """Build cardParamMap for Step 2 (AWAITING_CONFIRM): options + confirm/back/cancel visible, printers hidden.

    v3.4: merges current options line into status_text line 2; keeps options_text='' for backward compatibility.
    """
    body = _build_body_markdown(job)
    options_line = format_options_text(job.color_mode, job.duplex)
    status_text = _clean_card_text(f"已选：{printer.display_name}\n{options_line}")
    params = {
        "flowStatus": "3",
        "title": "选择打印机",
        "file_name": _clean_card_text(job.file_name),
        "page_info": f"{job.page_count} 页" if job.page_count and job.page_count > 0 else "",
        "file_size": format_file_size(job.file_size) if job.file_size > 0 else "",
        "body": body,
        "content": body,
        "status_text": status_text,
        "show_buttons": "false",
        "job_id": str(job.id or ""),
    }
    params.update(_dynamic_button_params(printers, show_buttons=False))
    params.update(
        _v3_option_and_control_params(
            color_mode=job.color_mode,
            duplex=job.duplex,
            show_printers=False,
            show_options=True,
            show_confirm=True,
            show_back=True,
            show_continue=False,
            show_cancel=True,
            show_color_option=printer.supports_color,
            duplex_label=_duplex_button_label_for_printer(printer),
            options_text_override="",
        )
    )
    return params


def build_awaiting_flip_card_params(
    job: PrintJob,
    printers: Mapping[str, PrinterConfig],
    *,
    status_text: str = DEFAULT_AWAITING_FLIP_STATUS_TEXT,
) -> dict[str, str]:
    """Build cardParamMap for manual-duplex AWAITING_FLIP stage.

    Printer, option, confirm, and back buttons are hidden; only '继续打偶数页' and '取消打印' are visible.
    v3.4: single concise flip guidance line in status_text; keeps options_text='' for backward compatibility.
    """
    body = _build_body_markdown(job)
    params = {
        "flowStatus": "3",
        "title": "选择打印机",
        "file_name": _clean_card_text(job.file_name),
        "page_info": f"{job.page_count} 页" if job.page_count and job.page_count > 0 else "",
        "file_size": format_file_size(job.file_size) if job.file_size > 0 else "",
        "body": body,
        "content": body,
        "status_text": _clean_card_text(status_text),
        "show_buttons": "false",
        "job_id": str(job.id or ""),
    }
    params.update(_dynamic_button_params(printers, show_buttons=False))
    params.update(
        _v3_option_and_control_params(
            color_mode=job.color_mode,
            duplex=job.duplex,
            show_printers=False,
            show_options=False,
            show_confirm=False,
            show_back=False,
            show_continue=True,
            show_cancel=True,
            options_text_override="",
        )
    )
    return params


def build_terminal_card_params(
    job: PrintJob,
    printers: Mapping[str, PrinterConfig],
    *,
    status_text: str,
) -> dict[str, str]:
    """Build cardParamMap for terminal card state (all buttons hidden, options_text cleared)."""
    body = _build_body_markdown(job)
    params = {
        "flowStatus": "3",
        "title": "选择打印机",
        "file_name": _clean_card_text(job.file_name),
        "page_info": f"{job.page_count} 页" if job.page_count and job.page_count > 0 else "",
        "file_size": format_file_size(job.file_size) if job.file_size > 0 else "",
        "body": body,
        "content": body,
        "status_text": _clean_card_text(status_text),
        "show_buttons": "false",
        "job_id": str(job.id or ""),
    }
    params.update(_dynamic_button_params(printers, show_buttons=False))
    params.update(
        _v3_option_and_control_params(
            color_mode=job.color_mode,
            duplex=job.duplex,
            show_printers=False,
            show_options=False,
            show_confirm=False,
            show_back=False,
            show_continue=False,
            show_cancel=False,
            options_text_override="",
        )
    )
    return params


def parse_card_callback_payload(payload: Mapping[str, Any]) -> Optional[CardCallbackEvent]:
    """Parse DingTalk Stream `/v1.0/card/instances/callback` payload into CardCallbackEvent.

    Supports both DingTalk's JSON-stringified `content` field and pre-parsed dicts.
    Recognizes action from `cardPrivateData.params.action`, `cardPrivateData.actionIds[0]`,
    or top-level `action`.
    """
    if not isinstance(payload, Mapping):
        return None

    clicker = str(payload.get("userId") or payload.get("senderStaffId") or "").strip()
    out_track_id = str(payload.get("outTrackId") or payload.get("cardInstanceId") or "").strip()

    raw_content = payload.get("content")
    if isinstance(raw_content, str):
        try:
            content = json.loads(raw_content) if raw_content.strip() else {}
        except json.JSONDecodeError:
            content = {}
    elif isinstance(raw_content, Mapping):
        content = dict(raw_content)
    else:
        content = {}

    private_data = content.get("cardPrivateData")
    if not isinstance(private_data, Mapping):
        private_data = {}

    params = private_data.get("params")
    if not isinstance(params, Mapping):
        params = {}

    action_ids = private_data.get("actionIds")
    first_action_id = ""
    if isinstance(action_ids, list) and action_ids:
        first_action_id = str(action_ids[0] or "").strip()

    action = (
        str(params.get("action") or "").strip()
        or first_action_id
        or str(content.get("action") or "").strip()
    )

    job_id_raw = params.get("job_id") or content.get("job_id")
    job_id: Optional[int] = None
    if job_id_raw is not None and str(job_id_raw).strip().isdigit():
        job_id = int(str(job_id_raw).strip())
    elif out_track_id.startswith("print_job_"):
        parts = out_track_id.split("_")
        if len(parts) >= 3 and parts[2].isdigit():
            job_id = int(parts[2])

    if not out_track_id and job_id is None:
        return None
    if not action:
        return None

    return CardCallbackEvent(
        clicker_staff_id=clicker,
        out_track_id=out_track_id,
        action=action,
        job_id=job_id,
    )


class CardMessenger(ABC):
    """Abstract transport for sending and updating interactive cards."""

    @abstractmethod
    def send_selection_card(
        self,
        *,
        template_id: str,
        user_staff_id: str,
        out_track_id: str,
        card_params: dict[str, str],
    ) -> str:
        """Create and deliver a single-chat interactive card. Returns out_track_id."""

    @abstractmethod
    def update_card(
        self,
        *,
        out_track_id: str,
        card_params: dict[str, str],
    ) -> bool:
        """Update an existing card instance's cardParamMap. Returns True on success."""


class MockCardMessenger(CardMessenger):
    """In-memory mock card messenger for unit tests and local simulation."""

    def __init__(
        self,
        *,
        fail_send: Optional[str] = None,
        fail_update: bool = False,
    ) -> None:
        self.fail_send = fail_send
        self.fail_update = fail_update
        self.sent_cards: list[dict[str, Any]] = []
        self.updated_cards: list[dict[str, Any]] = []
        self.cards_by_id: dict[str, dict[str, Any]] = {}

    def send_selection_card(
        self,
        *,
        template_id: str,
        user_staff_id: str,
        out_track_id: str,
        card_params: dict[str, str],
    ) -> str:
        if self.fail_send:
            raise CardError(self.fail_send)
        record = {
            "template_id": template_id,
            "user_staff_id": user_staff_id,
            "out_track_id": out_track_id,
            "card_params": dict(card_params),
        }
        self.sent_cards.append(record)
        self.cards_by_id[out_track_id] = dict(record)
        return out_track_id

    def update_card(
        self,
        *,
        out_track_id: str,
        card_params: dict[str, str],
    ) -> bool:
        if self.fail_update:
            return False
        record = {
            "out_track_id": out_track_id,
            "card_params": dict(card_params),
        }
        self.updated_cards.append(record)
        if out_track_id in self.cards_by_id:
            self.cards_by_id[out_track_id]["card_params"] = dict(card_params)
        else:
            self.cards_by_id[out_track_id] = dict(record)
        return True


class DingTalkCardMessenger(CardMessenger):
    """Production card messenger calling DingTalk `/v1.0/card/instances*` APIs."""

    def __init__(
        self,
        access_token_provider: Callable[[], str],
        *,
        api_base: str = DINGTALK_API_BASE,
        timeout_seconds: float = 15.0,
        http_client: Optional[httpx.Client] = None,
    ) -> None:
        self._get_token = access_token_provider
        self.api_base = api_base.rstrip("/")
        self.timeout_seconds = timeout_seconds
        self._http_client = http_client

    def _client(self) -> tuple[httpx.Client, bool]:
        if self._http_client is not None:
            return self._http_client, False
        return httpx.Client(timeout=self.timeout_seconds), True

    def _headers(self) -> dict[str, str]:
        token = self._get_token()
        if not token:
            raise CardError("无法获取钉钉 accessToken")
        return {
            "Content-Type": "application/json",
            "Accept": "*/*",
            "x-acs-dingtalk-access-token": token,
        }

    def send_selection_card(
        self,
        *,
        template_id: str,
        user_staff_id: str,
        out_track_id: str,
        card_params: dict[str, str],
    ) -> str:
        if not template_id:
            raise CardError("未配置卡片模板 ID")
        headers = self._headers()
        create_body = {
            "cardTemplateId": template_id,
            "outTrackId": out_track_id,
            "cardData": {"cardParamMap": card_params},
            "callbackType": "STREAM",
            "imRobotOpenSpaceModel": {"supportForward": False},
        }
        deliver_body = {
            "outTrackId": out_track_id,
            "openSpaceId": f"dtv1.card//IM_ROBOT.{user_staff_id}",
            "imRobotOpenDeliverModel": {"spaceType": "IM_ROBOT"},
            "userIdType": 1,
        }

        client, should_close = self._client()
        try:
            r1 = client.post(
                f"{self.api_base}/v1.0/card/instances",
                headers=headers,
                json=create_body,
                timeout=self.timeout_seconds,
            )
            r1.raise_for_status()

            r2 = client.post(
                f"{self.api_base}/v1.0/card/instances/deliver",
                headers=headers,
                json=deliver_body,
                timeout=self.timeout_seconds,
            )
            r2.raise_for_status()
            return out_track_id
        except Exception as exc:
            raise CardError(f"发送钉钉选机卡片失败: {type(exc).__name__}") from exc
        finally:
            if should_close:
                client.close()

    def update_card(
        self,
        *,
        out_track_id: str,
        card_params: dict[str, str],
    ) -> bool:
        if not out_track_id:
            return False
        try:
            headers = self._headers()
        except CardError as exc:
            logger.error("更新卡片失败（获取 token 异常）: %s", exc)
            return False

        body = {
            "outTrackId": out_track_id,
            "cardData": {"cardParamMap": card_params},
        }
        client, should_close = self._client()
        try:
            resp = client.put(
                f"{self.api_base}/v1.0/card/instances",
                headers=headers,
                json=body,
                timeout=self.timeout_seconds,
            )
            resp.raise_for_status()
            return True
        except Exception as exc:
            logger.error(
                "更新钉钉卡片失败 out_track_id=%s err=%s",
                out_track_id,
                type(exc).__name__,
            )
            return False
        finally:
            if should_close:
                client.close()

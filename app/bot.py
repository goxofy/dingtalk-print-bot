"""DingTalk Stream mode bot adapter (single-chat file/picture/richText intake + card callbacks)."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Callable, Optional

import httpx
from dingtalk_stream import (
    AckMessage,
    CallbackHandler,
    CallbackMessage,
    ChatbotHandler,
    ChatbotMessage,
    Credential,
    DingTalkStreamClient,
)

from app.cards import DINGTALK_API_BASE, parse_card_callback_payload
from app.config import AppConfig
from app.models import IncomingFileMessage
from app.service import PrintBotService

logger = logging.getLogger("dingtalk_print_bot.bot")

TOPIC_CARD_CALLBACK = CallbackHandler.TOPIC_CARD_CALLBACK


class DingTalkUserNotifier:
    """Proactive single-chat text sender via `/v1.0/robot/oToMessages/batchSend`.

    Used as fallback when sessionWebhook is unavailable (e.g., after restart or long
    manual-duplex flip waits).
    """

    def __init__(
        self,
        access_token_provider: Callable[[], str],
        robot_code: str,
        *,
        api_base: str = DINGTALK_API_BASE,
        timeout_seconds: float = 15.0,
        http_client: Optional[httpx.Client] = None,
    ) -> None:
        self._get_token = access_token_provider
        self.robot_code = robot_code
        self.api_base = api_base.rstrip("/")
        self.timeout_seconds = timeout_seconds
        self._http_client = http_client

    def __call__(self, staff_id: str, text: str) -> None:
        if not staff_id or not text or not self.robot_code:
            return
        token = self._get_token()
        if not token:
            logger.error("主动单聊通知失败：无法获取钉钉 accessToken")
            return
        body = {
            "robotCode": self.robot_code,
            "userIds": [staff_id],
            "msgKey": "sampleText",
            "msgParam": json.dumps({"content": text}, ensure_ascii=False),
        }
        headers = {
            "Content-Type": "application/json",
            "Accept": "*/*",
            "x-acs-dingtalk-access-token": token,
        }
        client = self._http_client or httpx.Client(timeout=self.timeout_seconds)
        should_close = self._http_client is None
        try:
            resp = client.post(
                f"{self.api_base}/v1.0/robot/oToMessages/batchSend",
                headers=headers,
                json=body,
                timeout=self.timeout_seconds,
            )
            resp.raise_for_status()
        except Exception as exc:
            logger.error("主动单聊通知失败 staff_id=%s err=%s", staff_id, type(exc).__name__)
        finally:
            if should_close:
                client.close()


def parse_stream_messages(payload: dict[str, Any]) -> list[IncomingFileMessage]:
    """Parse a DingTalk Stream chatbot callback dict into 0..N IncomingFileMessages.

    - `file`: returns 1 file message.
    - `picture`: returns 1 picture message.
    - `richText`: extracts every picture element (with downloadCode / pictureDownloadCode)
      in `content.richText` as an independent print job using distinct dedup keys
      `{msgId}#img{idx}` so multiple images in one richText message do not collide;
      text elements are ignored.
    - Other types (text, chatRecord, audio, video, etc.): returns [].
    """
    msg_type = str(payload.get("msgtype") or "").strip()
    msg_id = str(payload.get("msgId") or "").strip()
    sender_staff_id = str(payload.get("senderStaffId") or "").strip()
    sender_nick = str(payload.get("senderNick") or "").strip()
    conversation_type = str(payload.get("conversationType") or "").strip()

    content = payload.get("content") or {}
    if not isinstance(content, dict):
        content = {}

    if msg_type == "file":
        download_code = str(content.get("downloadCode") or "").strip()
        file_name = str(content.get("fileName") or "").strip() or f"file_{msg_id[:8]}"
        file_size_raw = content.get("fileSize")
        file_size_hint = int(file_size_raw) if str(file_size_raw or "").isdigit() else None
        return [
            IncomingFileMessage(
                msg_id=msg_id,
                sender_staff_id=sender_staff_id,
                sender_nick=sender_nick,
                conversation_type=conversation_type,
                msg_type="file",
                file_name=file_name,
                download_code=download_code,
                file_size_hint=file_size_hint,
            )
        ]

    if msg_type == "picture":
        download_code = str(
            content.get("downloadCode")
            or content.get("pictureDownloadCode")
            or ""
        ).strip()
        short_id = msg_id[:8] if msg_id else "img"
        # Extension will be detected from magic bytes right after download
        file_name = f"image_{short_id}"
        return [
            IncomingFileMessage(
                msg_id=msg_id,
                sender_staff_id=sender_staff_id,
                sender_nick=sender_nick,
                conversation_type=conversation_type,
                msg_type="picture",
                file_name=file_name,
                download_code=download_code,
            )
        ]

    if msg_type == "richText":
        items = content.get("richText")
        if not isinstance(items, list):
            return []
        short_id = msg_id[:8] if msg_id else "img"
        results: list[IncomingFileMessage] = []
        img_index = 0
        for item in items:
            if not isinstance(item, dict):
                continue
            item_type = str(item.get("type") or "").strip().lower()
            download_code = str(
                item.get("downloadCode")
                or item.get("pictureDownloadCode")
                or ""
            ).strip()
            # Ignore pure text elements; accept picture items carrying a downloadCode
            if not download_code:
                continue
            if item_type and item_type != "picture":
                continue
            img_index += 1
            results.append(
                IncomingFileMessage(
                    msg_id=f"{msg_id}#img{img_index}",
                    sender_staff_id=sender_staff_id,
                    sender_nick=sender_nick,
                    conversation_type=conversation_type,
                    msg_type="picture",
                    file_name=f"image_{short_id}_{img_index}",
                    download_code=download_code,
                )
            )
        return results

    return []


def parse_stream_payload(payload: dict[str, Any]) -> Optional[IncomingFileMessage]:
    """Compatibility wrapper returning the first IncomingFileMessage, or None."""
    msgs = parse_stream_messages(payload)
    return msgs[0] if msgs else None


def build_non_file_reply(msg_type: str, config: AppConfig) -> str:
    """Build user-facing guidance or rejection text for non-printable message types."""
    allowed = "、".join(config.limits.allowed_extensions)

    if msg_type == "chatRecord":
        return (
            "❌ 暂不支持打印「合并转发」消息：因钉钉平台限制，合并转发仅会向机器人推送聊天摘要，"
            "不提供其中的文件下载凭证（downloadCode）。请改为逐个直接发送或单条转发给机器人后再打印。"
        )

    if msg_type in ("text", "richText"):
        if config.card.enabled and config.card.has_template:
            target_hint = "收到后将发送选机卡片，点击目标打印机即可排队打印。"
        else:
            default_p = config.get_printer()
            target_hint = (
                f"收到后将自动提交到{default_p.format_queue_target()}打印队列。"
            )
        return (
            f"请直接在本单聊窗口发送待打印的文件或图片（支持 {allowed}，"
            f"单文件不超过 {config.limits.max_file_size_mb}MB），"
            f"{target_hint}"
        )

    return (
        f"❌ 暂不支持消息类型「{msg_type or '未知'}」，"
        f"请直接发送文件或图片（支持 {allowed}）。"
    )


class PrintChatbotHandler(ChatbotHandler):
    """Stream ChatbotHandler routing single-chat file/picture/richText messages to PrintBotService."""

    def __init__(self, service: PrintBotService) -> None:
        super().__init__()
        self.service = service

    async def process(self, callback: CallbackMessage):
        payload = callback.data if isinstance(callback.data, dict) else {}
        incoming = ChatbotMessage.from_dict(payload)

        def send_reply(text: str) -> None:
            self.reply_text(text, incoming)

        file_msgs = parse_stream_messages(payload)
        if file_msgs:
            # Run blocking download/convert off the asyncio event loop;
            # each image in a richText message becomes its own print job & selection card.
            for file_msg in file_msgs:
                outcome = await asyncio.to_thread(
                    self.service.handle_file_message,
                    file_msg,
                    reply_cb=send_reply,
                )
                # Avoid spamming multiple identical alerts if chat type or whitelist fails
                if (
                    not outcome.accepted
                    and outcome.job is None
                    and (
                        file_msg.conversation_type != "1"
                        or file_msg.sender_staff_id
                        not in self.service.config.allowed_staff_ids
                    )
                ):
                    break
            return AckMessage.STATUS_OK, "OK"

        # Non-file message handling (text, pure-text richText, chatRecord, audio, video, etc.)
        sender_staff_id = str(payload.get("senderStaffId") or "").strip()
        conversation_type = str(payload.get("conversationType") or "").strip()
        msg_type = str(payload.get("msgtype") or "").strip()

        if conversation_type != "1":
            return AckMessage.STATUS_OK, "OK"

        if sender_staff_id not in self.service.config.allowed_staff_ids:
            await asyncio.to_thread(
                send_reply,
                f"⚠️ 权限告警：您的账号不在允许打印的白名单内（staffId={sender_staff_id or '未知'}）。",
            )
            return AckMessage.STATUS_OK, "OK"

        help_text = build_non_file_reply(msg_type, self.service.config)
        await asyncio.to_thread(send_reply, help_text)
        return AckMessage.STATUS_OK, "OK"


class PrintCardCallbackHandler(CallbackHandler):
    """Stream CallbackHandler for `/v1.0/card/instances/callback` button clicks."""

    def __init__(self, service: PrintBotService) -> None:
        super().__init__()
        self.service = service

    async def process(self, callback: CallbackMessage):
        payload = callback.data if isinstance(callback.data, dict) else {}
        event = parse_card_callback_payload(payload)
        if event is None:
            logger.warning("忽略无法解析的卡片回调消息")
            return AckMessage.STATUS_OK, "OK"

        await asyncio.to_thread(self.service.handle_card_callback, event)
        return AckMessage.STATUS_OK, "OK"


def build_stream_client(
    config: AppConfig,
    service: PrintBotService,
) -> DingTalkStreamClient:
    """Create and wire up the DingTalk Stream client (chatbot + card callbacks)."""
    if not config.credentials.is_complete():
        raise ValueError(
            "缺少钉钉凭证：请通过 .env 或环境变量配置 "
            "DINGTALK_CLIENT_ID、DINGTALK_CLIENT_SECRET、DINGTALK_ROBOT_CODE"
        )

    credential = Credential(
        config.credentials.client_id,
        config.credentials.client_secret,
    )
    client = DingTalkStreamClient(credential)
    client.register_callback_handler(
        ChatbotMessage.TOPIC,
        PrintChatbotHandler(service),
    )
    client.register_callback_handler(
        TOPIC_CARD_CALLBACK,
        PrintCardCallbackHandler(service),
    )
    return client

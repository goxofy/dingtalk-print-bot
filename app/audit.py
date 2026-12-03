"""Security-conscious audit logging (never logs file contents)."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Optional

from app.models import utc_now_iso

logger = logging.getLogger("dingtalk_print_bot.audit")


class AuditLogger:
    """Records only allowed metadata: timestamp, sender, filename, pages, printer, result."""

    def __init__(self, log_dir: Path) -> None:
        self.log_dir = Path(log_dir)
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.audit_file = self.log_dir / "audit.jsonl"

    def record(
        self,
        *,
        msg_id: str,
        sender_staff_id: str,
        file_name: str,
        page_count: int,
        printer_id: str,
        printer_name: str,
        result: str,
        detail: Optional[str] = None,
    ) -> dict:
        entry = {
            "timestamp": utc_now_iso(),
            "msg_id": msg_id,
            "sender_staff_id": sender_staff_id,
            "file_name": file_name,
            "page_count": page_count,
            "printer_id": printer_id,
            "printer_name": printer_name,
            "result": result,
        }
        if detail:
            entry["detail"] = detail

        with self.audit_file.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")

        logger.info(
            "audit msg_id=%s sender=%s file=%s pages=%s printer=%s(%s) result=%s",
            msg_id,
            sender_staff_id,
            file_name,
            page_count,
            printer_id,
            printer_name,
            result,
        )
        return entry

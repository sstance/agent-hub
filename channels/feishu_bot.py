"""Official Feishu Bot adapter with Interactive Approval Cards & Callback Parsing.

Works zero-dependency via `lark-cli --as bot` for sending interactive cards and replies,
and provides structured Feishu Interactive Card builders + card-action callback parsing
(compatible with Feishu Open Platform WebSocket / Event Subscription callbacks).
"""

from __future__ import annotations

import json
import shutil
import subprocess
from typing import Any, Callable, Dict, List, Optional

from core.registry import register_platform
from core.types import IncomingEvent, PlatformAdapter


def build_approval_card(
    task_id: str,
    title: str,
    body_markdown: str,
    bot_id: str,
    stage: str = "pending_confirm",
) -> Dict[str, Any]:
    """Build a Feishu Interactive Card JSON (schema 2.0 compatible) with mobile action buttons."""
    confirm_label = "确认执行" if stage == "pending_confirm" else "确认发回原群"
    header_template = "blue" if stage == "pending_confirm" else "green"

    return {
        "config": {"wide_screen_mode": True},
        "header": {
            "title": {"tag": "plain_text", "content": title},
            "template": header_template,
        },
        "elements": [
            {"tag": "markdown", "content": body_markdown},
            {"tag": "hr"},
            {
                "tag": "action",
                "actions": [
                    {
                        "tag": "button",
                        "text": {"tag": "plain_text", "content": confirm_label},
                        "type": "primary",
                        "value": {"action": "approve", "task_id": task_id, "bot_id": bot_id},
                    },
                    {
                        "tag": "button",
                        "text": {"tag": "plain_text", "content": "取消"},
                        "type": "danger",
                        "value": {"action": "cancel", "task_id": task_id},
                    },
                ],
            },
        ],
    }


def build_morning_digest_card(date_str: str, digest_markdown: str, has_failures: bool = False) -> Dict[str, Any]:
    """Build a concise Feishu Interactive Card for the Master Brain morning digest."""
    return {
        "config": {"wide_screen_mode": True},
        "header": {
            "title": {"tag": "plain_text", "content": f"早间任务晨报 · {date_str}"},
            "template": "red" if has_failures else "green",
        },
        "elements": [
            {"tag": "markdown", "content": digest_markdown},
        ],
    }


def parse_card_action_event(payload: Dict[str, Any], owner_chat_id: str) -> Optional[IncomingEvent]:
    """Convert a Feishu card.action.trigger callback payload into a normalized owner command event."""
    event = payload.get("event") or payload
    action = event.get("action") or {}
    val = action.get("value") or {}
    if isinstance(val, str):
        try:
            val = json.loads(val)
        except json.JSONDecodeError:
            return None

    act = str(val.get("action", "")).strip().lower()
    task_id = str(val.get("task_id", "")).strip().upper()
    if not act or not task_id:
        return None

    if act == "approve":
        text = f"确认 #{task_id}"
    elif act == "cancel":
        text = f"取消 #{task_id}"
    elif act == "switch" and val.get("bot_id"):
        text = f"切换 #{task_id} {val['bot_id']}"
    else:
        return None

    token = str(event.get("token") or payload.get("header", {}).get("event_id") or f"card_{act}_{task_id}")
    operator = (event.get("operator") or {}).get("open_id") or "owner"
    return IncomingEvent(
        platform="feishu-bot",
        chat_id=owner_chat_id,
        chat_type="p2p",
        message_id=token,
        sender_name=str(operator),
        text=text,
        raw={"card_action": val},
    )


class FeishuBotPlatform(PlatformAdapter):
    """Official Feishu Bot adapter supporting interactive cards via `lark-cli --as bot`."""

    name = "feishu-bot"

    def __init__(
        self,
        owner_chat_id: str = "",
        dry_run: bool = False,
    ) -> None:
        self.owner_chat_id = owner_chat_id
        self.dry_run = dry_run
        self.lark_bin = shutil.which("lark-cli") or "lark-cli"

    def start(self, on_event: Callable[[IncomingEvent], Optional[str]]) -> None:
        try:
            import lark_oapi  # type: ignore  # noqa: F401
        except ImportError:
            raise RuntimeError(
                "Native WebSocket push requires optional `lark-oapi` SDK (`pip install lark-oapi`). "
                "For zero-dependency usage, use `serve --platform feishu-user` or call `send_card()` / `parse_card_action_event()`."
            )

    def _send_card_via_lark_cli(self, chat_id: str, card: Dict[str, Any]) -> None:
        card_json = json.dumps(card, ensure_ascii=False)
        if self.dry_run or not chat_id:
            print(f"[feishu-bot dry-run card -> {chat_id or 'owner'}]\n{card_json}\n")
            return
        cmd = [
            self.lark_bin,
            "im",
            "+messages-send",
            "--as",
            "bot",
            "--chat-id",
            chat_id,
            "--msg-type",
            "interactive",
            "--content",
            card_json,
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            raise RuntimeError(f"lark-cli bot card send failed ({proc.returncode}): {proc.stderr.strip()}")

    def send_card(self, chat_id: str, card: Dict[str, Any]) -> None:
        self._send_card_via_lark_cli(chat_id, card)

    def send_to_owner(self, title: str, body: str) -> None:
        card = {
            "config": {"wide_screen_mode": True},
            "header": {"title": {"tag": "plain_text", "content": title}, "template": "blue"},
            "elements": [{"tag": "markdown", "content": body}],
        }
        self._send_card_via_lark_cli(self.owner_chat_id, card)

    def reply(self, event: IncomingEvent, body: str) -> None:
        if self.dry_run or not event.message_id:
            print(f"[feishu-bot dry-run reply -> {event.chat_id} / {event.message_id}]\n{body}\n")
            return
        cmd = [
            self.lark_bin,
            "im",
            "+messages-reply",
            "--as",
            "bot",
            "--message-id",
            event.message_id,
            "--text",
            body,
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            raise RuntimeError(f"lark-cli bot reply failed ({proc.returncode}): {proc.stderr.strip()}")


register_platform("feishu-bot", FeishuBotPlatform)

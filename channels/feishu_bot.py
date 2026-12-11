"""Official Feishu Bot adapter with Real-Time WebSocket Long Connection & Interactive Cards.

Features:
- Real-time (<1s) inbound message push via Feishu Open Platform WebSocket (`lark-oapi` ws.Client),
  requiring NO public domain or webhook server.
- Clean Feishu Interactive Card rendering for Master Brain replies, approval gates, and morning digests.
- Zero-config credential discovery (explicit config -> env vars -> `~/.lark-cli/config.json`).
- Worker thread dispatch so long Codex/Claude runs never block the WebSocket heartbeat.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple

from channels.feishu_user import extract_feishu_text
from core.registry import register_platform
from core.types import IncomingEvent, PlatformAdapter


def resolve_feishu_credentials(app_id: str = "", app_secret: str = "") -> Tuple[str, str]:
    """Resolve Feishu app_id and app_secret from args, env vars, or local lark-cli config."""
    aid = app_id.strip() or os.environ.get("FEISHU_APP_ID", "").strip()
    asec = app_secret.strip() or os.environ.get("FEISHU_APP_SECRET", "").strip()
    if aid and asec:
        return aid, asec

    cfg_path = Path.home() / ".lark-cli" / "config.json"
    try:
        if cfg_path.exists():
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
            apps = data.get("apps") or []
            if apps and isinstance(apps[0], dict):
                entry = apps[0]
                aid = aid or str(entry.get("appId") or entry.get("app_id") or "").strip()
                raw_sec = entry.get("appSecret") or entry.get("app_secret")
                if not asec and isinstance(raw_sec, str):
                    asec = raw_sec.strip()
                elif not asec and isinstance(raw_sec, dict) and raw_sec.get("id"):
                    # Try macOS Keychain lookup for lark-cli managed secrets
                    sec_id = str(raw_sec["id"])
                    for svc in ("lark-cli", "feishu-cli", sec_id):
                        proc = subprocess.run(
                            ["security", "find-generic-password", "-a", sec_id, "-s", svc, "-w"],
                            capture_output=True,
                            text=True,
                            check=False,
                        )
                        if proc.returncode == 0 and proc.stdout.strip():
                            asec = proc.stdout.strip()
                            break
                    if not asec:
                        proc = subprocess.run(
                            ["security", "find-generic-password", "-a", sec_id, "-w"],
                            capture_output=True,
                            text=True,
                            check=False,
                        )
                        if proc.returncode == 0 and proc.stdout.strip():
                            asec = proc.stdout.strip()
    except OSError:
        pass
    return aid, asec


def build_approval_card(
    task_id: str,
    title: str,
    body_markdown: str,
    bot_id: str,
    stage: str = "pending_confirm",
) -> Dict[str, Any]:
    """Build a Feishu Interactive Card JSON with mobile action buttons."""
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
    """Official Feishu Bot adapter with Real-Time WebSocket push & Interactive Cards."""

    name = "feishu-bot"

    def __init__(
        self,
        owner_chat_id: str = "",
        owner_name: str = "",
        app_id: str = "",
        app_secret: str = "",
        dry_run: bool = False,
    ) -> None:
        self.owner_chat_id = owner_chat_id
        self.owner_name = owner_name
        self.app_id = app_id
        self.app_secret = app_secret
        self.dry_run = dry_run
        self.lark_bin = shutil.which("lark-cli") or "lark-cli"

    def _normalize_ws_message(self, data: Any) -> Optional[IncomingEvent]:
        """Normalize a lark-oapi P2ImMessageReceiveV1 event into an IncomingEvent."""
        event = getattr(data, "event", None)
        if event is None:
            return None
        msg = getattr(event, "message", None)
        sender = getattr(event, "sender", None)
        if msg is None:
            return None

        chat_id = str(getattr(msg, "chat_id", "") or "").strip()
        chat_type = str(getattr(msg, "chat_type", "p2p") or "p2p").strip()
        message_id = str(getattr(msg, "message_id", "") or "").strip()
        msg_type = str(getattr(msg, "message_type", "text") or "text").strip()
        raw_content = str(getattr(msg, "content", "") or "")
        sender_type = str(getattr(sender, "sender_type", "user") or "user")
        sender_id_obj = getattr(sender, "sender_id", None)
        sender_name = str(getattr(sender_id_obj, "open_id", "") or "user")

        if not message_id or not chat_id:
            return None
        if sender_type == "app":
            return None

        text = extract_feishu_text({"msg_type": msg_type, "body": {"content": raw_content}})
        if not text:
            return None

        thread_id = getattr(msg, "thread_id", None) or getattr(msg, "root_id", None)
        return IncomingEvent(
            platform=self.name,
            chat_id=chat_id,
            chat_type=chat_type,
            message_id=message_id,
            sender_name=sender_name,
            text=text,
            thread_id=str(thread_id) if thread_id else None,
            raw={"msg_type": msg_type, "sender_type": sender_type},
        )

    def start(self, on_event: Callable[[IncomingEvent], Optional[str]], once: bool = False) -> None:
        try:
            import lark_oapi as lark  # type: ignore
        except ImportError:
            raise RuntimeError(
                "Real-time WebSocket requires `lark-oapi` (`python3 -m pip install --user lark-oapi`)."
            )

        app_id, app_secret = resolve_feishu_credentials(self.app_id, self.app_secret)
        if not app_id or not app_secret:
            raise RuntimeError(
                "Missing Feishu app_id / app_secret. Set `feishu.app_id` & `feishu.app_secret` in projects.json "
                "or export FEISHU_APP_ID and FEISHU_APP_SECRET."
            )

        def _on_message(data: Any) -> None:
            ev = self._normalize_ws_message(data)
            if ev is None:
                return
            print(f"[feishu-bot ws] <- {ev.chat_type} {ev.chat_id}: {ev.text[:80]}", flush=True)

            def _worker() -> None:
                try:
                    on_event(ev)
                except Exception as exc:
                    print(f"[feishu-bot ws] Handler error: {exc}", flush=True)

            threading.Thread(target=_worker, daemon=True).start()

        event_handler = (
            lark.EventDispatcherHandler.builder("", "")
            .register_p2_im_message_receive_v1(_on_message)
            .build()
        )
        print(
            f"[feishu-bot] Connecting real-time WebSocket (app_id={app_id}, owner_chat={self.owner_chat_id or 'auto'}, dry_run={self.dry_run})...",
            flush=True,
        )
        ws_client = lark.ws.Client(
            app_id,
            app_secret,
            event_handler=event_handler,
            log_level=lark.LogLevel.INFO,
        )
        ws_client.start()

    def _send_card_via_lark_cli(self, chat_id: str, card: Dict[str, Any]) -> Optional[str]:
        card_json = json.dumps(card, ensure_ascii=False)
        if self.dry_run or not chat_id:
            print(f"[feishu-bot dry-run card -> {chat_id or 'owner'}]\n{card_json}\n", flush=True)
            return None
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
        try:
            payload = json.loads(proc.stdout or "{}")
            data = payload.get("data") or {}
            return str(data.get("message_id") or "") or None
        except json.JSONDecodeError:
            return None

    def send_card(self, chat_id: str, card: Dict[str, Any]) -> Optional[str]:
        return self._send_card_via_lark_cli(chat_id, card)

    def send_to_owner(self, title: str, body: str, template: str = "blue") -> Optional[str]:
        card = {
            "config": {"wide_screen_mode": True},
            "header": {"title": {"tag": "plain_text", "content": title}, "template": template},
            "elements": [{"tag": "markdown", "content": body}],
        }
        return self._send_card_via_lark_cli(self.owner_chat_id, card)

    def update_owner_card(self, message_id: str, title: str, body: str, template: str = "blue") -> bool:
        if self.dry_run or not message_id:
            return False
        card = {
            "config": {"wide_screen_mode": True},
            "header": {"title": {"tag": "plain_text", "content": title}, "template": template},
            "elements": [{"tag": "markdown", "content": body}],
        }
        data_json = json.dumps({"content": json.dumps(card, ensure_ascii=False)}, ensure_ascii=False)
        cmd = [
            self.lark_bin,
            "im",
            "messages",
            "patch",
            "--as",
            "bot",
            "--message-id",
            message_id,
            "--data",
            data_json,
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        return proc.returncode == 0

    def reply(self, event: IncomingEvent, body: str) -> None:
        if self.dry_run or not event.message_id:
            print(f"[feishu-bot dry-run reply -> {event.chat_id} / {event.message_id}]\n{body}\n", flush=True)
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

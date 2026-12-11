"""Feishu personal-identity adapter powered by official `lark-cli`.

Designed for mobile-first Feishu workflows:
- Polls allowlisted group chats (@owner) and owner control chat via `lark-cli im +chat-messages-list`.
- Normalizes text, rich-text (post), image, and merge_forward payloads.
- Coalesces burst messages from the same sender within a short window (15s).
- Sends review previews to owner and replies back to origin chat via `lark-cli`.
"""

from __future__ import annotations

import datetime as _dt
import json
import shutil
import subprocess
import time
from typing import Callable, Dict, List, Optional

from core.registry import register_platform
from core.types import IncomingEvent, PlatformAdapter


def parse_feishu_timestamp(raw_ts: object) -> int:
    """Parse Feishu create_time from epoch s/ms or lark-cli formatted datetime strings."""
    text = str(raw_ts or "").strip()
    if not text:
        return 0
    if text.isdigit():
        return int(text[:10]) if len(text) >= 10 else int(text)
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            dt = _dt.datetime.strptime(text, fmt)
            return int(dt.timestamp())
        except ValueError:
            continue
    try:
        dt = _dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
        return int(dt.timestamp())
    except ValueError:
        return 0


def extract_feishu_text(msg: dict) -> str:
    """Extract readable text from either lark-cli (+chat-messages-list) or raw OpenAPI payloads."""
    msg_type = msg.get("msg_type", "text")
    body = msg.get("body") or {}
    has_top_content = "content" in msg and msg.get("content") is not None
    raw_content = body.get("content") if "content" in body else (msg.get("content", "") if has_top_content else "")

    # lark-cli +chat-messages-list pre-renders post/interactive/text into top-level `content`
    if isinstance(raw_content, str):
        stripped = raw_content.strip()
        if stripped and not (stripped.startswith("{") and stripped.endswith("}")):
            if msg_type == "merge_forward" and not stripped:
                return "[合并转发聊天记录]"
            return stripped

    if isinstance(raw_content, dict):
        parsed = raw_content
    else:
        try:
            parsed = json.loads(raw_content) if raw_content else {}
        except json.JSONDecodeError:
            parsed = {"text": str(raw_content)}

    if msg_type == "text":
        return str(parsed.get("text", "")).strip()

    if msg_type == "post":
        parts: List[str] = []
        title = parsed.get("title")
        if title:
            parts.append(str(title))
        for para in parsed.get("content", []) or []:
            line = "".join(
                str(el.get("text", "")) if el.get("tag") in {"text", "a", "at"} else ""
                for el in (para or [])
            ).strip()
            if line:
                parts.append(line)
        return "\n".join(parts).strip()

    if msg_type == "image":
        key = parsed.get("image_key", "")
        return f"[图片附件: {key}]" if key else "[图片附件]"

    if msg_type == "file":
        fname = parsed.get("file_name", "unknown")
        return f"[文件附件: {fname}]"

    if msg_type == "merge_forward":
        return "[合并转发聊天记录]"

    return f"[{msg_type}] {str(raw_content)[:200]}".strip()


def coalesce_burst_events(events: List[IncomingEvent], window_sec: int = 15) -> List[IncomingEvent]:
    """Merge rapid consecutive messages from the same sender in the same chat/thread."""
    if not events:
        return []
    merged: List[IncomingEvent] = []
    for ev in events:
        ts = int(ev.raw.get("create_time_sec", 0))
        if merged:
            prev = merged[-1]
            prev_ts = int(prev.raw.get("create_time_sec", 0))
            same_bucket = (
                prev.chat_id == ev.chat_id
                and prev.sender_name == ev.sender_name
                and (prev.thread_id or "") == (ev.thread_id or "")
            )
            if same_bucket and abs(ts - prev_ts) <= window_sec:
                prev.text = f"{prev.text}\n{ev.text}".strip()
                prev.raw["create_time_sec"] = max(ts, prev_ts)
                continue
        merged.append(ev)
    return merged


class FeishuUserPlatform(PlatformAdapter):
    name = "feishu-user"

    def __init__(
        self,
        identity: str = "user",
        owner_name: str = "",
        owner_chat_id: str = "",
        watch_chats: Optional[List[str]] = None,
        open_chats: Optional[List[str]] = None,
        bot_name: str = "",
        poll_interval_sec: int = 30,
        dry_run: bool = False,
        owner_notify_as: str = "bot",
    ) -> None:
        self.identity = identity
        self.owner_name = owner_name
        self.owner_chat_id = owner_chat_id
        self.watch_chats = watch_chats or []
        self.open_chats = open_chats or []
        self.bot_name = bot_name
        self.poll_interval_sec = poll_interval_sec
        self.dry_run = dry_run
        self.owner_notify_as = owner_notify_as
        self.lark_bin = shutil.which("lark-cli") or "lark-cli"
        self._last_group_scan_ts: float = 0.0

    def list_bot_chats(self) -> List[dict]:
        """List all group chats where the Feishu bot identity is a member (read-only)."""
        cmd = [
            self.lark_bin,
            "api",
            "GET",
            "/open-apis/im/v1/chats",
            "--as",
            self.owner_notify_as,
            "--params",
            '{"page_size":50}',
            "--format",
            "json",
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            return []
        try:
            payload = json.loads(proc.stdout or "{}")
            return list((payload.get("data") or {}).get("items") or [])
        except json.JSONDecodeError:
            return []

    def fetch_recent_messages(self, chat_id: str, start_iso: str, end_iso: str) -> List[dict]:
        """Read messages from a Feishu chat via lark-cli (read-only)."""
        cmd = [
            self.lark_bin,
            "im",
            "+chat-messages-list",
            "--as",
            self.identity,
            "--chat-id",
            chat_id,
            "--start",
            start_iso,
            "--end",
            end_iso,
            "--order",
            "asc",
            "--page-size",
            "50",
            "--no-reactions",
            "--format",
            "json",
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            raise RuntimeError(f"lark-cli failed ({proc.returncode}): {proc.stderr.strip()}")
        payload = json.loads(proc.stdout or "{}")
        data = payload.get("data") or {}
        if isinstance(data.get("messages"), list):
            return data["messages"]
        return data.get("items", [])

    def normalize_messages(self, chat_id: str, chat_type: str, items: List[dict]) -> List[IncomingEvent]:
        events: List[IncomingEvent] = []
        # Build a lightweight snapshot of the last 10 non-deleted messages in THIS chat only
        # so when a user @mentions the bot ("总结一下上面说的"), the bot sees recent group context.
        recent_lines: List[str] = []
        for m in items[-10:]:
            if m.get("deleted") is True:
                continue
            s_name = (m.get("sender") or {}).get("name") or (m.get("sender") or {}).get("id") or "?"
            t_str = str(m.get("create_time", ""))
            body_preview = extract_feishu_text(m).replace("\n", " ")[:220]
            if body_preview:
                recent_lines.append(f"[{t_str}] {s_name}: {body_preview}")
        recent_context = "\n".join(recent_lines)

        for msg in items:
            if msg.get("deleted") is True:
                continue
            mid = str(msg.get("message_id", "")).strip()
            if not mid:
                continue
            sender_obj = msg.get("sender") or {}
            # Skip bot/app-sent messages in owner control chat and open bot groups to prevent self-loops / bot wars
            if (chat_id == self.owner_chat_id or chat_type == "open_group") and sender_obj.get("sender_type") == "app":
                continue
            text = extract_feishu_text(msg)
            mentions = msg.get("mentions") or []
            # In open bot groups, ANY member mentioning @bot_name can operate the bot directly
            if chat_type == "open_group":
                if self.bot_name:
                    mentioned_bot = any(self.bot_name in str(m.get("name", "")) for m in mentions) or (
                        f"@{self.bot_name}" in text
                    )
                    if not mentioned_bot:
                        continue
            # In standard watched business groups, require mentioning owner_name if configured
            elif chat_type == "group" and self.owner_name and chat_id != self.owner_chat_id:
                mentioned = any(self.owner_name in str(m.get("name", "")) for m in mentions) or (
                    f"@{self.owner_name}" in text
                )
                if not mentioned:
                    continue

            ts_sec = parse_feishu_timestamp(msg.get("create_time"))
            sender = (msg.get("sender") or {}).get("name") or (msg.get("sender") or {}).get("id") or "unknown"
            thread_id = msg.get("thread_id") or msg.get("root_id") or None
            events.append(
                IncomingEvent(
                    platform=self.name,
                    chat_id=chat_id,
                    chat_type=chat_type,
                    message_id=mid,
                    sender_name=str(sender),
                    text=text,
                    thread_id=str(thread_id) if thread_id else None,
                    quoted_text=recent_context or None,
                    raw={"create_time_sec": ts_sec, "msg_type": msg.get("msg_type", "text")},
                )
            )
        return coalesce_burst_events(events)

    def poll_once(
        self,
        on_event: Callable[[IncomingEvent], Optional[str]],
        lookback_sec: int = 120,
        on_bot_chats: Optional[Callable[[List[dict]], None]] = None,
    ) -> int:
        """Poll all configured watch chats + open-bot chats + owner control chat once."""
        if on_bot_chats is not None and (time.time() - self._last_group_scan_ts >= 30.0):
            self._last_group_scan_ts = time.time()
            try:
                chats = self.list_bot_chats()
                if chats:
                    on_bot_chats(chats)
            except Exception as exc:
                print(f"[feishu-user] Group discovery error: {exc}")

        now = _dt.datetime.now().astimezone()
        start = now - _dt.timedelta(seconds=lookback_sec)
        start_iso = start.isoformat(timespec="seconds")
        end_iso = now.isoformat(timespec="seconds")

        targets: Dict[str, str] = {cid: "group" for cid in self.watch_chats}
        for cid in self.open_chats:
            targets[cid] = "open_group"
        if self.owner_chat_id:
            targets[self.owner_chat_id] = "p2p"

        handled = 0
        for cid, ctype in targets.items():
            items = self.fetch_recent_messages(cid, start_iso, end_iso)
            for ev in self.normalize_messages(cid, ctype, items):
                res = on_event(ev)
                if res is not None:
                    handled += 1
        return handled

    def start(
        self,
        on_event: Callable[[IncomingEvent], Optional[str]],
        once: bool = False,
        on_bot_chats: Optional[Callable[[List[dict]], None]] = None,
    ) -> None:
        print(
            f"[feishu-user] Polling {len(self.watch_chats)} group(s) + {len(self.open_chats)} open-bot group(s) + owner chat every {self.poll_interval_sec}s "
            f"(identity={self.identity}, dry_run={self.dry_run})"
        )
        while True:
            try:
                self.poll_once(on_event, on_bot_chats=on_bot_chats)
            except Exception as exc:
                print(f"[feishu-user] Poll error: {exc}")
            if once:
                break
            time.sleep(self.poll_interval_sec)

    def _build_send_cmd(
        self,
        chat_id: str,
        text: str,
        reply_to: Optional[str] = None,
        card_json: Optional[str] = None,
        identity_override: Optional[str] = None,
    ) -> List[str]:
        as_id = identity_override or self.identity
        if reply_to:
            cmd = [
                self.lark_bin,
                "im",
                "+messages-reply",
                "--as",
                as_id,
                "--message-id",
                reply_to,
            ]
        else:
            cmd = [
                self.lark_bin,
                "im",
                "+messages-send",
                "--as",
                as_id,
                "--chat-id",
                chat_id,
            ]
        if card_json is not None:
            cmd.extend(["--msg-type", "interactive", "--content", card_json])
        else:
            cmd.extend(["--text", text])
        return cmd

    def _send_via_lark_cli(
        self,
        chat_id: str,
        text: str,
        reply_to: Optional[str] = None,
        card_json: Optional[str] = None,
        identity_override: Optional[str] = None,
    ) -> Optional[str]:
        if self.dry_run or (not chat_id and not reply_to):
            preview = card_json if card_json is not None else text
            print(f"[feishu-user dry-run -> {chat_id or reply_to or 'owner'}]\n{preview}\n")
            return None
        cmd = self._build_send_cmd(
            chat_id,
            text,
            reply_to=reply_to,
            card_json=card_json,
            identity_override=identity_override,
        )
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            raise RuntimeError(f"lark-cli send failed ({proc.returncode}): {proc.stderr.strip()}")
        try:
            payload = json.loads(proc.stdout or "{}")
            data = payload.get("data") or {}
            return str(data.get("message_id") or "") or None
        except json.JSONDecodeError:
            return None

    def send_card(self, chat_id: str, card: dict) -> Optional[str]:
        return self._send_via_lark_cli(chat_id, "", card_json=json.dumps(card, ensure_ascii=False))

    def send_group_card(
        self,
        chat_id: str,
        title: str,
        body: str,
        template: str = "blue",
        reply_to: Optional[str] = None,
    ) -> Optional[str]:
        """Send an interactive card to an open bot group as the bot identity."""
        card = {
            "config": {"wide_screen_mode": True},
            "header": {
                "title": {"tag": "plain_text", "content": title},
                "template": template,
            },
            "elements": [
                {"tag": "markdown", "content": body},
            ],
        }
        return self._send_via_lark_cli(
            chat_id,
            "",
            reply_to=reply_to,
            card_json=json.dumps(card, ensure_ascii=False),
            identity_override=self.owner_notify_as,
        )

    def send_to_owner(self, title: str, body: str, template: str = "blue") -> Optional[str]:
        card = {
            "config": {"wide_screen_mode": True},
            "header": {
                "title": {"tag": "plain_text", "content": title},
                "template": template,
            },
            "elements": [
                {"tag": "markdown", "content": body},
            ],
        }
        return self._send_via_lark_cli(
            self.owner_chat_id,
            "",
            card_json=json.dumps(card, ensure_ascii=False),
            identity_override=self.owner_notify_as,
        )

    def update_owner_card(self, message_id: str, title: str, body: str, template: str = "blue") -> bool:
        """Update a previously sent interactive status card in-place via `lark-cli im messages patch`."""
        if self.dry_run or not message_id:
            return False
        card = {
            "config": {"wide_screen_mode": True},
            "header": {
                "title": {"tag": "plain_text", "content": title},
                "template": template,
            },
            "elements": [
                {"tag": "markdown", "content": body},
            ],
        }
        data_json = json.dumps({"content": json.dumps(card, ensure_ascii=False)}, ensure_ascii=False)
        cmd = [
            self.lark_bin,
            "im",
            "messages",
            "patch",
            "--as",
            self.owner_notify_as,
            "--message-id",
            message_id,
            "--data",
            data_json,
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        return proc.returncode == 0

    def reply(self, event: IncomingEvent, body: str) -> None:
        self._send_via_lark_cli(event.chat_id, body, reply_to=event.message_id)


register_platform("feishu-user", FeishuUserPlatform)

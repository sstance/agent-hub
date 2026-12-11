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


def extract_feishu_text(msg: dict) -> str:
    """Extract readable text from a Feishu message payload (text / post / image / merge_forward)."""
    msg_type = msg.get("msg_type", "text")
    body = msg.get("body") or {}
    raw_content = body.get("content", "")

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
        poll_interval_sec: int = 30,
        dry_run: bool = False,
    ) -> None:
        self.identity = identity
        self.owner_name = owner_name
        self.owner_chat_id = owner_chat_id
        self.watch_chats = watch_chats or []
        self.poll_interval_sec = poll_interval_sec
        self.dry_run = dry_run
        self.lark_bin = shutil.which("lark-cli") or "lark-cli"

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
        return payload.get("data", {}).get("items", [])

    def normalize_messages(self, chat_id: str, chat_type: str, items: List[dict]) -> List[IncomingEvent]:
        events: List[IncomingEvent] = []
        for msg in items:
            mid = str(msg.get("message_id", "")).strip()
            if not mid:
                continue
            text = extract_feishu_text(msg)
            mentions = msg.get("mentions") or []
            # In group chats, require mentioning owner_name if configured (skip irrelevant chatter)
            if chat_type == "group" and self.owner_name and chat_id != self.owner_chat_id:
                mentioned = any(self.owner_name in str(m.get("name", "")) for m in mentions) or (
                    f"@{self.owner_name}" in text
                )
                if not mentioned:
                    continue

            raw_ts = str(msg.get("create_time", "0"))
            ts_sec = int(raw_ts[:10]) if raw_ts.isdigit() and len(raw_ts) >= 10 else 0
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
                    raw={"create_time_sec": ts_sec, "msg_type": msg.get("msg_type", "text")},
                )
            )
        return coalesce_burst_events(events)

    def poll_once(
        self,
        on_event: Callable[[IncomingEvent], Optional[str]],
        lookback_sec: int = 120,
    ) -> int:
        """Poll all configured watch chats + owner control chat once."""
        now = _dt.datetime.now().astimezone()
        start = now - _dt.timedelta(seconds=lookback_sec)
        start_iso = start.isoformat(timespec="seconds")
        end_iso = now.isoformat(timespec="seconds")

        targets: Dict[str, str] = {cid: "group" for cid in self.watch_chats}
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

    def start(self, on_event: Callable[[IncomingEvent], Optional[str]], once: bool = False) -> None:
        print(
            f"[feishu-user] Polling {len(self.watch_chats)} group(s) + owner chat every {self.poll_interval_sec}s "
            f"(identity={self.identity}, dry_run={self.dry_run})"
        )
        while True:
            try:
                self.poll_once(on_event)
            except Exception as exc:
                print(f"[feishu-user] Poll error: {exc}")
            if once:
                break
            time.sleep(self.poll_interval_sec)

    def _send_via_lark_cli(self, chat_id: str, text: str, reply_to: Optional[str] = None) -> None:
        if self.dry_run or not chat_id:
            print(f"[feishu-user dry-run -> {chat_id or 'owner'}]\n{text}\n")
            return
        cmd = [
            self.lark_bin,
            "im",
            "+messages-send",
            "--as",
            self.identity,
            "--chat-id",
            chat_id,
            "--text",
            text,
        ]
        if reply_to:
            cmd.extend(["--reply-to", reply_to])
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            raise RuntimeError(f"lark-cli send failed ({proc.returncode}): {proc.stderr.strip()}")

    def send_to_owner(self, title: str, body: str) -> None:
        msg = f"【{title}】\n{body}"
        self._send_via_lark_cli(self.owner_chat_id, msg)

    def reply(self, event: IncomingEvent, body: str) -> None:
        self._send_via_lark_cli(event.chat_id, body, reply_to=event.message_id)


register_platform("feishu-user", FeishuUserPlatform)

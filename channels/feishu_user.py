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
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from channels.feishu_docs import extract_feishu_doc_urls, fetch_feishu_docs_context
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
            seg_parts: List[str] = []
            for el in (para or []):
                if not isinstance(el, dict):
                    continue
                tag = el.get("tag")
                if tag == "a":
                    t = str(el.get("text", "")).strip()
                    href = str(el.get("href", "")).strip()
                    seg_parts.append(f"{t} ({href})" if (t and href and href not in t) else (href or t))
                elif tag in {"text", "at"}:
                    seg_parts.append(str(el.get("text", "")))
            line = "".join(seg_parts).strip()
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


_IMG_KEY_RE = re.compile(r"\b(img_[A-Za-z0-9_-]{8,})\b")


def extract_feishu_image_keys(msg: dict) -> List[str]:
    """Extract all Feishu image_key values from image, post (rich text), or pre-rendered lark-cli payloads."""
    keys: List[str] = []

    def _add(k: object) -> None:
        s = str(k or "").strip()
        if s and s not in keys:
            keys.append(s)

    msg_type = msg.get("msg_type", "text")
    body = msg.get("body") or {}
    has_top_content = "content" in msg and msg.get("content") is not None
    raw_content = body.get("content") if "content" in body else (msg.get("content", "") if has_top_content else "")

    parsed: dict = {}
    if isinstance(raw_content, dict):
        parsed = raw_content
    elif isinstance(raw_content, str):
        stripped = raw_content.strip()
        if stripped.startswith("{") and stripped.endswith("}"):
            try:
                obj = json.loads(stripped)
                if isinstance(obj, dict):
                    parsed = obj
            except json.JSONDecodeError:
                pass
        for m in _IMG_KEY_RE.findall(stripped):
            _add(m)

    if msg_type == "image" and parsed.get("image_key"):
        _add(parsed.get("image_key"))
    elif msg_type == "post":
        for para in parsed.get("content", []) or []:
            for el in (para or []):
                if isinstance(el, dict) and el.get("tag") == "img" and el.get("image_key"):
                    _add(el.get("image_key"))
    return keys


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
                for att in ev.attachments:
                    if att not in prev.attachments:
                        prev.attachments.append(att)
                if ev.raw.get("doc_context"):
                    prev_doc = str(prev.raw.get("doc_context", "")).strip()
                    ev_doc = str(ev.raw.get("doc_context", "")).strip()
                    prev.raw["doc_context"] = f"{prev_doc}\n\n{ev_doc}".strip() if prev_doc else ev_doc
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
        media_dir: Optional[Path] = None,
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
        self.media_dir = (media_dir or Path("/tmp/agent-hub-media")).expanduser()
        self.lark_bin = shutil.which("lark-cli") or "lark-cli"
        self._last_group_scan_ts: float = 0.0
        self._realtime_active: bool = False

    def download_message_image(self, message_id: str, image_key: str) -> Optional[Path]:
        """Download a Feishu image resource via `lark-cli im +messages-resources-download` into `media_dir`."""
        safe_key = re.sub(r"[^A-Za-z0-9_-]", "_", image_key)
        if self.dry_run:
            return self.media_dir / f"{safe_key}.png"

        self.media_dir.mkdir(parents=True, exist_ok=True)
        # Reuse cached download if already present
        for existing in self.media_dir.glob(f"{safe_key}.*"):
            if existing.is_file() and existing.stat().st_size > 0:
                return existing

        identities = [self.identity]
        if self.owner_notify_as and self.owner_notify_as not in identities:
            identities.append(self.owner_notify_as)

        for ident in identities:
            cmd = [
                self.lark_bin,
                "im",
                "+messages-resources-download",
                "--as",
                ident,
                "--message-id",
                message_id,
                "--file-key",
                image_key,
                "--type",
                "image",
                "--output",
                safe_key,
                "--format",
                "json",
            ]
            proc = subprocess.run(cmd, cwd=str(self.media_dir), capture_output=True, text=True, check=False)
            if proc.returncode == 0:
                try:
                    payload = json.loads(proc.stdout or "{}")
                    saved = (payload.get("data") or {}).get("saved_path") or payload.get("saved_path")
                    if saved:
                        p = Path(str(saved))
                        if not p.is_absolute():
                            p = (self.media_dir / p).resolve()
                        if p.is_file():
                            return p
                except json.JSONDecodeError:
                    pass
                for cand in self.media_dir.glob(f"{safe_key}*"):
                    if cand.is_file() and cand.stat().st_size > 0:
                        return cand
        return None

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

        # Track recent image messages & Feishu doc links per sender in this chat
        # so "send screenshot / doc link then @bot" works seamlessly.
        recent_sender_images: Dict[str, List[Tuple[int, str, str]]] = {}
        recent_sender_docs: Dict[str, List[Tuple[int, str]]] = {}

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

            ts_sec = parse_feishu_timestamp(msg.get("create_time"))
            sender_key = str(sender_obj.get("id") or sender_obj.get("name") or "unknown")
            msg_img_keys = extract_feishu_image_keys(msg)
            if msg_img_keys:
                bucket = recent_sender_images.setdefault(sender_key, [])
                for k in msg_img_keys:
                    bucket.append((ts_sec, mid, k))

            text = extract_feishu_text(msg)
            msg_doc_urls = extract_feishu_doc_urls(text)
            if not msg_doc_urls:
                raw_c = (msg.get("body") or {}).get("content") or msg.get("content") or ""
                msg_doc_urls = extract_feishu_doc_urls(str(raw_c))
            if msg_doc_urls:
                dbucket = recent_sender_docs.setdefault(sender_key, [])
                for u in msg_doc_urls:
                    dbucket.append((ts_sec, u))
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

            # Collect image refs from this message, or from the same sender's recent image(s) within 120s
            img_refs: List[Tuple[str, str]] = [(mid, k) for k in msg_img_keys]
            if not img_refs and sender_key in recent_sender_images:
                for img_ts, img_mid, img_key in reversed(recent_sender_images[sender_key]):
                    if ts_sec == 0 or img_ts == 0 or abs(ts_sec - img_ts) <= 120:
                        if (img_mid, img_key) not in img_refs:
                            img_refs.append((img_mid, img_key))
                    if len(img_refs) >= 4:
                        break
                img_refs.reverse()

            downloaded_paths: List[str] = []
            for img_mid, img_key in img_refs[:4]:
                local_path = self.download_message_image(img_mid, img_key)
                if local_path is not None:
                    p_str = str(local_path)
                    if p_str not in downloaded_paths:
                        downloaded_paths.append(p_str)

            # Collect Feishu doc URLs from this message, or from the same sender's recent message within 120s
            doc_urls: List[str] = list(msg_doc_urls)
            if not doc_urls and sender_key in recent_sender_docs:
                for doc_ts, doc_url in reversed(recent_sender_docs[sender_key]):
                    if ts_sec == 0 or doc_ts == 0 or abs(ts_sec - doc_ts) <= 120:
                        if doc_url not in doc_urls:
                            doc_urls.append(doc_url)
                    if len(doc_urls) >= 3:
                        break
                doc_urls.reverse()

            doc_context = ""
            if doc_urls:
                doc_context = fetch_feishu_docs_context(
                    doc_urls,
                    identity=self.identity,
                    dry_run=self.dry_run,
                )

            sender = sender_obj.get("name") or sender_obj.get("id") or "unknown"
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
                    attachments=downloaded_paths,
                    raw={
                        "create_time_sec": ts_sec,
                        "msg_type": msg.get("msg_type", "text"),
                        "doc_urls": doc_urls,
                        "doc_context": doc_context,
                    },
                )
            )
        return coalesce_burst_events(events)

    def parse_realtime_event_line(self, line: str) -> Optional[IncomingEvent]:
        """Parse one NDJSON line from `lark-cli event consume im.message.receive_v1 --as bot`."""
        stripped = str(line or "").strip()
        if not stripped or not stripped.startswith("{"):
            return None
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError:
            return None
        if not isinstance(obj, dict):
            return None

        # Support flat lark-cli event payload OR nested `data` / `event.message` envelopes
        data = obj.get("data") if isinstance(obj.get("data"), dict) else obj
        if isinstance(data.get("event"), dict) and isinstance(data["event"].get("message"), dict):
            ev_box = data["event"]
            msg_obj = dict(ev_box["message"])
            if "sender" in ev_box and "sender" not in msg_obj:
                msg_obj["sender"] = ev_box["sender"]
        else:
            msg_obj = dict(data)

        chat_id = str(msg_obj.get("chat_id", "")).strip()
        mid = str(msg_obj.get("message_id") or msg_obj.get("id") or "").strip()
        if not chat_id or not mid:
            return None
        msg_obj["message_id"] = mid

        if chat_id == self.owner_chat_id:
            ctype = "p2p"
        elif chat_id in self.open_chats:
            ctype = "open_group"
        elif chat_id in self.watch_chats:
            ctype = "group"
        else:
            return None

        events = self.normalize_messages(chat_id, ctype, [msg_obj])
        return events[0] if events else None

    def _start_realtime_listener(self, on_event: Callable[[IncomingEvent], Optional[str]]) -> None:
        """Background thread consuming `im.message.receive_v1` via lark-cli event bus (no app_secret needed)."""
        if self.dry_run:
            return

        def _loop() -> None:
            backoff = 15
            while True:
                cmd = [self.lark_bin, "event", "consume", "im.message.receive_v1", "--as", self.owner_notify_as]
                proc: Optional[subprocess.Popen] = None
                try:
                    proc = subprocess.Popen(
                        cmd,
                        stdin=subprocess.PIPE,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                        bufsize=1,
                    )
                    # Wait briefly to verify the event bus didn't immediately reject startup
                    time.sleep(2.0)
                    if proc.poll() is not None:
                        err = (proc.stderr.read() if proc.stderr else "").strip()
                        print(f"[feishu-realtime] Unavailable (falling back to polling): {err[:180]}")
                        self._realtime_active = False
                    else:
                        self._realtime_active = True
                        backoff = 15
                        print("[feishu-realtime] Subscribed to im.message.receive_v1 (sub-second push active)")
                        assert proc.stdout is not None
                        for line in proc.stdout:
                            ev = self.parse_realtime_event_line(line)
                            if ev is not None:
                                try:
                                    on_event(ev)
                                except Exception as exc:
                                    print(f"[feishu-realtime] Dispatch error: {exc}")
                        proc.wait()
                except Exception as exc:
                    print(f"[feishu-realtime] Listener error: {exc}")
                finally:
                    self._realtime_active = False
                    if proc is not None and proc.poll() is None:
                        proc.kill()
                time.sleep(backoff)
                backoff = min(backoff * 2, 120)

        t = threading.Thread(target=_loop, name="feishu-realtime", daemon=True)
        t.start()

    def poll_once(
        self,
        on_event: Callable[[IncomingEvent], Optional[str]],
        lookback_sec: int = 120,
        on_bot_chats: Optional[Callable[[List[dict]], None]] = None,
        on_tick: Optional[Callable[[], None]] = None,
    ) -> int:
        """Poll configured watch chats (+ open-bot & owner chats as fallback when realtime isn't active)."""
        if on_tick is not None:
            try:
                on_tick()
            except Exception as exc:
                print(f"[feishu-user] Periodic hook error: {exc}")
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
        on_tick: Optional[Callable[[], None]] = None,
    ) -> None:
        if not once:
            self._start_realtime_listener(on_event)
        print(
            f"[feishu-user] Polling {len(self.watch_chats)} group(s) + {len(self.open_chats)} open-bot group(s) + owner chat "
            f"(base={self.poll_interval_sec}s, realtime_slowdown=30s, identity={self.identity}, dry_run={self.dry_run})"
        )
        while True:
            try:
                self.poll_once(on_event, on_bot_chats=on_bot_chats, on_tick=on_tick)
            except Exception as exc:
                print(f"[feishu-user] Poll error: {exc}")
            if once:
                break
            sleep_sec = max(self.poll_interval_sec, 30) if self._realtime_active else self.poll_interval_sec
            time.sleep(sleep_sec)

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

"""Feishu personal-identity adapter powered by official `lark-cli`.

Designed for mobile-first Feishu workflows:
- Polls allowlisted group chats (@owner) and direct messages via `lark-cli im +chat-messages-list`.
- Deduplicates by message_id in SQLite.
- Sends review previews to owner before ever posting back to a group chat.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from typing import Callable, List

from agent_hub.core.registry import register_platform
from agent_hub.core.types import IncomingEvent, PlatformAdapter


class FeishuUserPlatform(PlatformAdapter):
    name = "feishu-user"

    def __init__(self, identity: str = "user") -> None:
        self.identity = identity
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

    def start(self, on_event: Callable[[IncomingEvent], str]) -> None:
        raise NotImplementedError(
            "v0.2 milestone: continuous Feishu polling daemon. "
            "Use `fetch_recent_messages()` or `agent-hub run` in v0.1."
        )

    def send_to_owner(self, title: str, body: str) -> None:
        print(f"[feishu-user -> owner] {title}\n{body}")

    def reply(self, event: IncomingEvent, body: str) -> None:
        print(f"[feishu-user -> {event.chat_id}] {body}")


register_platform("feishu-user", FeishuUserPlatform)

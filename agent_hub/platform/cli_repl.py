"""Local CLI REPL platform adapter for zero-config 1-minute testing."""

from __future__ import annotations

import uuid
from typing import Callable

from agent_hub.core.registry import register_platform
from agent_hub.core.types import IncomingEvent, PlatformAdapter


class CliReplPlatform(PlatformAdapter):
    name = "cli"

    def start(self, on_event: Callable[[IncomingEvent], str]) -> None:
        print("agent-hub local REPL ready. Type a message (or 'exit' to quit).")
        while True:
            try:
                text = input("\nYou> ").strip()
            except (EOFError, KeyboardInterrupt):
                print()
                break
            if not text or text.lower() in {"exit", "quit"}:
                break
            evt = IncomingEvent(
                platform="cli",
                chat_id="local-cli",
                chat_type="cli",
                message_id=str(uuid.uuid4()),
                sender_name="owner",
                text=text,
            )
            reply_text = on_event(evt)
            self.reply(evt, reply_text)

    def send_to_owner(self, title: str, body: str) -> None:
        print(f"\n=== [{title}] ===\n{body}\n")

    def reply(self, event: IncomingEvent, body: str) -> None:
        print(f"\nHub> {body}")


register_platform("cli", CliReplPlatform)

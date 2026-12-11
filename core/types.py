"""Core abstractions for agent-hub.

Dependency rule (inspired by cc-connect):
`core/` MUST NEVER import from `agent/`, `platform/`, `hub/`, `memory/`, or `scheduler/`.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional


@dataclass
class BotSpec:
    """Declarative configuration for an isolated project bot."""

    id: str
    name: str
    project_dir: Path
    harness: str = "codex"
    keywords: List[str] = field(default_factory=list)
    bound_chats: List[str] = field(default_factory=list)
    verify_cmd: str = ""
    description: str = ""


@dataclass
class ScheduleJob:
    """Script-first scheduled job owned by a project bot."""

    id: str
    bot_id: str
    cron: str
    cmd: str
    mode: str = "script_first"  # script_first | agent_only
    on_failure: str = "invoke_bot"  # invoke_bot | notify_only
    depends_on: List[str] = field(default_factory=list)
    description: str = ""


@dataclass
class IncomingEvent:
    """Normalized message event from any IM platform."""

    platform: str
    chat_id: str
    chat_type: str  # "group" | "p2p" | "cli"
    message_id: str
    sender_name: str
    text: str
    thread_id: Optional[str] = None
    quoted_text: Optional[str] = None
    attachments: List[str] = field(default_factory=list)
    raw: Dict[str, Any] = field(default_factory=dict)


@dataclass
class AgentRunOptions:
    """Execution options passed to an underlying CLI agent harness."""

    cwd: Path
    prompt: str
    isolated_home: Path
    ephemeral: bool = False
    extra_env: Dict[str, str] = field(default_factory=dict)
    image_paths: List[Path] = field(default_factory=list)
    # Tiered sandbox: "read" = read-only, no writes (open groups / auto-diagnosis);
    #                 "write" = workspace-write inside cwd (owner-approved or owner-direct tasks).
    access: str = "read"
    network: bool = False
    session_id: Optional[str] = None
    on_progress: Optional[Callable[[str], None]] = None
    timeout_sec: int = 600
    dry_run: bool = False


@dataclass
class AgentRunResult:
    """Normalized output returned by an agent harness."""

    ok: bool
    exit_code: int
    stdout: str
    stderr: str
    command: List[str]
    isolated_home: Path
    session_id: Optional[str] = None
    usage: Dict[str, int] = field(default_factory=dict)


@dataclass
class MasterAnswer:
    """Pruned, least-privilege response returned by Master Brain to a sub-bot."""

    from_bot: str
    query: str
    answer: str
    sources: List[str] = field(default_factory=list)
    truncated: bool = False


class AgentAdapter(ABC):
    """Interface for CLI coding agent harnesses (Codex, Claude Code, Antigravity, etc.)."""

    name: str

    @abstractmethod
    def prepare_isolated_home(self, isolated_home: Path) -> Path:
        """Ensure isolated home exists and symlinks auth without touching primary sessions."""

    @abstractmethod
    def build_command(self, opts: AgentRunOptions) -> List[str]:
        """Build the exact CLI invocation for the agent."""

    @abstractmethod
    def run(self, opts: AgentRunOptions) -> AgentRunResult:
        """Execute the agent in an isolated environment."""


class PlatformAdapter(ABC):
    """Interface for IM platforms (Feishu Bot, Feishu User/lark-cli, Slack, CLI REPL)."""

    name: str

    @abstractmethod
    def start(self, on_event: Callable[[IncomingEvent], str]) -> None:
        """Start receiving messages and dispatch them to on_event."""

    @abstractmethod
    def send_to_owner(self, title: str, body: str) -> None:
        """Send a confirmation/review card or digest to the owner."""

    @abstractmethod
    def reply(self, event: IncomingEvent, body: str) -> None:
        """Reply back to the original chat/thread."""

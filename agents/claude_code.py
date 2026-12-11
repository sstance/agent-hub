"""Claude Code CLI adapter with automatic isolated CLAUDE_CONFIG_DIR (zero primary clutter)."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import List, Optional

from core.registry import register_agent
from core.types import AgentAdapter, AgentRunOptions, AgentRunResult


class ClaudeCodeAdapter(AgentAdapter):
    name = "claude"

    def __init__(self, primary_home: Optional[Path] = None) -> None:
        self.primary_home = (primary_home or (Path.home() / ".claude")).expanduser()

    def prepare_isolated_home(self, isolated_home: Path) -> Path:
        """Create an isolated CLAUDE_CONFIG_DIR symlinking only auth/skills/settings (never projects/history)."""
        isolated_home = isolated_home.expanduser().resolve()
        isolated_home.mkdir(parents=True, exist_ok=True)

        # Symlink only credentials, settings & skills (NEVER symlink projects/ or history.jsonl)
        for shared_item in (".credentials.json", "settings.json", "skills"):
            src = self.primary_home / shared_item
            dst = isolated_home / shared_item
            try:
                src_exists = src.exists()
            except OSError:
                continue
            if src_exists and not dst.exists() and not dst.is_symlink():
                try:
                    os.symlink(src, dst)
                except OSError:
                    if src.is_file():
                        shutil.copy2(src, dst)

        return isolated_home

    def build_command(self, opts: AgentRunOptions) -> List[str]:
        binary = shutil.which("claude") or "claude"
        prompt = opts.prompt
        if opts.image_paths:
            paths_str = "\n".join(f"- {p}" for p in opts.image_paths)
            prompt = f"{prompt}\n\n[Attached local images — inspect with Read tool]\n{paths_str}"
        cmd = [binary, "-p", prompt, "--output-format", "text"]
        cmd.extend(["--permission-mode", "acceptEdits" if opts.access == "write" else "plan"])
        if opts.ephemeral:
            cmd.append("--no-session-persistence")
        return cmd

    def run(self, opts: AgentRunOptions) -> AgentRunResult:
        iso_home = self.prepare_isolated_home(opts.isolated_home)
        cmd = self.build_command(opts)
        if opts.dry_run:
            return AgentRunResult(
                ok=True,
                exit_code=0,
                stdout=f"[dry-run] CLAUDE_CONFIG_DIR={iso_home} cwd={opts.cwd}",
                stderr="",
                command=cmd,
                isolated_home=iso_home,
            )

        env = os.environ.copy()
        env["CLAUDE_CONFIG_DIR"] = str(iso_home)
        env.update(opts.extra_env)

        proc = subprocess.run(
            cmd,
            cwd=str(opts.cwd),
            env=env,
            capture_output=True,
            text=True,
            timeout=opts.timeout_sec,
            check=False,
        )
        return AgentRunResult(
            ok=proc.returncode == 0,
            exit_code=proc.returncode,
            stdout=proc.stdout,
            stderr=proc.stderr,
            command=cmd,
            isolated_home=iso_home,
        )


register_agent("claude", ClaudeCodeAdapter)

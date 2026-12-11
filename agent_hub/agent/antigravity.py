"""Antigravity (`agy`) CLI adapter."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import List

from agent_hub.core.registry import register_agent
from agent_hub.core.types import AgentAdapter, AgentRunOptions, AgentRunResult


class AntigravityAdapter(AgentAdapter):
    name = "antigravity"

    def prepare_isolated_home(self, isolated_home: Path) -> Path:
        isolated_home = isolated_home.expanduser().resolve()
        isolated_home.mkdir(parents=True, exist_ok=True)
        return isolated_home

    def build_command(self, opts: AgentRunOptions) -> List[str]:
        binary = shutil.which("agy") or "agy"
        return [binary, "chat", "--prompt", opts.prompt]

    def run(self, opts: AgentRunOptions) -> AgentRunResult:
        iso_home = self.prepare_isolated_home(opts.isolated_home)
        cmd = self.build_command(opts)
        if opts.dry_run:
            return AgentRunResult(
                ok=True,
                exit_code=0,
                stdout=f"[dry-run] agy cwd={opts.cwd}",
                stderr="",
                command=cmd,
                isolated_home=iso_home,
            )

        env = os.environ.copy()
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


register_agent("antigravity", AntigravityAdapter)

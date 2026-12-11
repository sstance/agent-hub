"""Codex CLI adapter with automatic isolated CODEX_HOME (zero main-Codex clutter)."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import List, Optional

from core.registry import register_agent
from core.types import AgentAdapter, AgentRunOptions, AgentRunResult


class CodexAdapter(AgentAdapter):
    name = "codex"

    def __init__(self, primary_home: Path | None = None) -> None:
        self.primary_home = (primary_home or (Path.home() / ".codex")).expanduser()

    def prepare_isolated_home(self, isolated_home: Path) -> Path:
        """Create an isolated CODEX_HOME that symlinks auth & skills but isolates sessions/state."""
        isolated_home = isolated_home.expanduser().resolve()
        isolated_home.mkdir(parents=True, exist_ok=True)

        # Symlink only login credentials & skills (NEVER symlink sessions/ or state_*.sqlite)
        for shared_item in ("auth.json", "skills"):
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

        # Keep a minimal clean config.toml if absent
        cfg = isolated_home / "config.toml"
        if not cfg.exists():
            cfg.write_text("# Isolated CODEX_HOME managed by agent-hub\n", encoding="utf-8")

        return isolated_home

    def build_command(self, opts: AgentRunOptions, output_file: Optional[Path] = None) -> List[str]:
        binary = shutil.which("codex") or "codex"
        cmd = [binary, "exec", "--skip-git-repo-check"]
        if opts.access == "write":
            cmd.extend(["-s", "workspace-write"])
            if opts.network:
                cmd.extend(["-c", "sandbox_workspace_write.network_access=true"])
        else:
            cmd.extend(["-s", "read-only"])
        if opts.ephemeral:
            cmd.append("--ephemeral")
        if output_file is not None:
            cmd.extend(["-o", str(output_file)])
        for img in opts.image_paths:
            cmd.extend(["-i", str(img)])
        cmd.append(opts.prompt)
        return cmd

    def run(self, opts: AgentRunOptions) -> AgentRunResult:
        iso_home = self.prepare_isolated_home(opts.isolated_home)
        if opts.dry_run:
            cmd = self.build_command(opts)
            return AgentRunResult(
                ok=True,
                exit_code=0,
                stdout=f"[dry-run] CODEX_HOME={iso_home} cwd={opts.cwd}",
                stderr="",
                command=cmd,
                isolated_home=iso_home,
            )

        env = os.environ.copy()
        env["CODEX_HOME"] = str(iso_home)
        env.update(opts.extra_env)

        with tempfile.NamedTemporaryFile(prefix="agent-hub-reply-", suffix=".md", delete=False) as tf:
            reply_path = Path(tf.name)
        cmd = self.build_command(opts, output_file=reply_path)
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(opts.cwd),
                env=env,
                capture_output=True,
                text=True,
                timeout=opts.timeout_sec,
                check=False,
            )
            clean_reply = ""
            if reply_path.exists():
                clean_reply = reply_path.read_text(encoding="utf-8", errors="replace").strip()
            final_stdout = clean_reply or proc.stdout
            return AgentRunResult(
                ok=proc.returncode == 0,
                exit_code=proc.returncode,
                stdout=final_stdout,
                stderr=proc.stderr,
                command=cmd,
                isolated_home=iso_home,
            )
        finally:
            try:
                reply_path.unlink(missing_ok=True)
            except OSError:
                pass


register_agent("codex", CodexAdapter)

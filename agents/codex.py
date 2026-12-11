"""Codex CLI adapter with isolated CODEX_HOME, per-chat `exec resume`, and `--json` live progress."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from core.registry import register_agent
from core.types import AgentAdapter, AgentRunOptions, AgentRunResult


def format_codex_progress_event(event: dict) -> Optional[str]:
    """Convert a `codex exec --json` NDJSON event into a concise human-readable progress line."""
    etype = str(event.get("type", ""))
    if etype == "turn.started":
        return "🧠 正在理解需求并规划步骤…"
    item = event.get("item")
    if not isinstance(item, dict):
        return None
    itype = str(item.get("type", ""))
    if etype == "item.started":
        if itype == "command_execution":
            cmd = " ".join(str(item.get("command", "")).split())[:64]
            return f"⚙️ 正在执行命令：`{cmd}`" if cmd else "⚙️ 正在执行本地命令…"
        if itype == "file_change":
            return "✏️ 正在修改项目文件…"
        if itype == "mcp_tool_call":
            tool = str(item.get("tool") or item.get("name") or "MCP")[:40]
            return f"🔌 正在调用工具：`{tool}`"
        if itype == "web_search":
            return "🔎 正在检索外部资料…"
        if itype == "reasoning":
            return "🧠 正在分析推理…"
    elif etype == "item.completed" and itype == "agent_message":
        return "💬 正在整理最终回复…"
    return None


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

    def build_command(
        self,
        opts: AgentRunOptions,
        output_file: Optional[Path] = None,
        json_stream: bool = True,
    ) -> List[str]:
        binary = shutil.which("codex") or "codex"
        sandbox_mode = "workspace-write" if opts.access == "write" else "read-only"
        use_resume = bool(opts.session_id and not opts.ephemeral)

        if use_resume:
            cmd = [binary, "exec", "resume", "--skip-git-repo-check"]
            cmd.extend(["-c", f'sandbox_mode="{sandbox_mode}"'])
        else:
            cmd = [binary, "exec", "--skip-git-repo-check", "-s", sandbox_mode]

        if opts.access == "write" and opts.network:
            cmd.extend(["-c", "sandbox_workspace_write.network_access=true"])
        if opts.ephemeral:
            cmd.append("--ephemeral")
        if json_stream:
            cmd.append("--json")
        if output_file is not None:
            cmd.extend(["-o", str(output_file)])
        for img in opts.image_paths:
            cmd.extend(["-i", str(img)])
        if use_resume:
            cmd.append(str(opts.session_id))
        cmd.append(opts.prompt)
        return cmd

    def _exec_streaming(
        self,
        cmd: List[str],
        opts: AgentRunOptions,
        env: Dict[str, str],
        reply_path: Path,
        iso_home: Path,
    ) -> AgentRunResult:
        proc = subprocess.Popen(
            cmd,
            cwd=str(opts.cwd),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )

        stderr_chunks: List[str] = []

        def _drain_stderr() -> None:
            if proc.stderr is not None:
                stderr_chunks.append(proc.stderr.read())

        err_thread = threading.Thread(target=_drain_stderr, daemon=True)
        err_thread.start()

        session_id: Optional[str] = opts.session_id
        usage: Dict[str, int] = {}
        agent_messages: List[str] = []
        raw_lines: List[str] = []

        timed_out = False
        timer = threading.Timer(opts.timeout_sec, proc.kill)
        timer.start()
        try:
            assert proc.stdout is not None
            for line in proc.stdout:
                raw_lines.append(line)
                stripped = line.strip()
                if not stripped or not stripped.startswith("{"):
                    continue
                try:
                    ev = json.loads(stripped)
                except json.JSONDecodeError:
                    continue
                if not isinstance(ev, dict):
                    continue

                etype = ev.get("type")
                if etype == "thread.started" and ev.get("thread_id"):
                    session_id = str(ev["thread_id"])
                elif etype == "turn.completed" and isinstance(ev.get("usage"), dict):
                    for k, v in ev["usage"].items():
                        if isinstance(v, int):
                            usage[str(k)] = v
                elif etype == "item.completed":
                    item = ev.get("item")
                    if isinstance(item, dict) and item.get("type") == "agent_message" and item.get("text"):
                        agent_messages.append(str(item["text"]))

                if opts.on_progress is not None:
                    hint = format_codex_progress_event(ev)
                    if hint:
                        try:
                            opts.on_progress(hint)
                        except Exception:
                            pass
            proc.wait()
        except Exception:
            proc.kill()
            proc.wait()
            timed_out = True
        finally:
            timer.cancel()
            err_thread.join(timeout=2)

        clean_reply = ""
        if reply_path.exists():
            clean_reply = reply_path.read_text(encoding="utf-8", errors="replace").strip()
        if not clean_reply and agent_messages:
            clean_reply = "\n\n".join(agent_messages).strip()
        final_stdout = clean_reply or "".join(raw_lines).strip()
        stderr_text = "".join(stderr_chunks)
        if timed_out:
            stderr_text = f"Codex timed out after {opts.timeout_sec}s\n{stderr_text}"

        return AgentRunResult(
            ok=(proc.returncode == 0 and not timed_out),
            exit_code=proc.returncode if proc.returncode is not None else -1,
            stdout=final_stdout,
            stderr=stderr_text,
            command=cmd,
            isolated_home=iso_home,
            session_id=session_id,
            usage=usage,
        )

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
                session_id=opts.session_id or "dry-run-session",
            )

        env = os.environ.copy()
        env["CODEX_HOME"] = str(iso_home)
        env.update(opts.extra_env)

        with tempfile.NamedTemporaryFile(prefix="agent-hub-reply-", suffix=".md", delete=False) as tf:
            reply_path = Path(tf.name)
        try:
            cmd = self.build_command(opts, output_file=reply_path, json_stream=True)
            res = self._exec_streaming(cmd, opts, env, reply_path, iso_home)
            # If resuming an older session failed, retry once cleanly as a fresh session
            if not res.ok and opts.session_id and not opts.ephemeral:
                fresh_opts = AgentRunOptions(
                    cwd=opts.cwd,
                    prompt=opts.prompt,
                    isolated_home=opts.isolated_home,
                    ephemeral=False,
                    extra_env=opts.extra_env,
                    image_paths=opts.image_paths,
                    access=opts.access,
                    network=opts.network,
                    session_id=None,
                    on_progress=opts.on_progress,
                    timeout_sec=opts.timeout_sec,
                    dry_run=False,
                )
                cmd2 = self.build_command(fresh_opts, output_file=reply_path, json_stream=True)
                res = self._exec_streaming(cmd2, fresh_opts, env, reply_path, iso_home)
            return res
        finally:
            try:
                reply_path.unlink(missing_ok=True)
            except OSError:
                pass


register_agent("codex", CodexAdapter)

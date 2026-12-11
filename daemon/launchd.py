"""macOS launchd hosting for agent-hub (survives IDE close, reboots, and crashes).

Design notes:
- Code is synced into `<workspace>/app/` before loading, because LaunchAgents are often denied
  access to TCC-protected folders such as ~/Desktop or ~/Documents.
- PATH is pinned explicitly (launchd starts with a minimal PATH, so `codex` / `lark-cli` would vanish).
- KeepAlive + ThrottleInterval auto-restart on crash without hot-looping.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import Dict, List, Optional
from xml.sax.saxutils import escape

DAEMON_LABEL = "io.agent-hub.daemon"
UI_LABEL = "io.agent-hub.ui"

_STANDARD_PATH = ["/usr/local/bin", "/opt/homebrew/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin"]
_SYNC_IGNORE = shutil.ignore_patterns(".git", "tests", "__pycache__", "*.pyc", ".DS_Store", "node_modules")


def build_launchd_path() -> str:
    """Pin a PATH containing the dirs of codex / lark-cli / claude / node / python."""
    dirs: List[str] = []
    for binary in ("codex", "lark-cli", "claude", "node", "python3"):
        found = shutil.which(binary)
        if found:
            d = str(Path(found).parent)
            if d not in dirs:
                dirs.append(d)
    for d in _STANDARD_PATH:
        if d not in dirs:
            dirs.append(d)
    return ":".join(dirs)


def render_launchd_plist(
    label: str,
    python_bin: str,
    workspace: Path,
    keep_awake: bool = True,
    app_dir: Optional[Path] = None,
    cli_args: Optional[List[str]] = None,
    env: Optional[Dict[str, str]] = None,
    log_name: str = "daemon.log",
) -> str:
    """Render a macOS LaunchAgent plist for running an agent-hub component in the background."""
    args: List[str] = []
    if keep_awake:
        args.extend(["/usr/bin/caffeinate", "-i"])
    tail = cli_args or ["serve", "--platform", "feishu-user"]
    args.extend([python_bin, "-u", "-m", "cmd.cli", "--workspace", str(workspace), *tail])
    args_xml = "\n".join(f"    <string>{escape(a)}</string>" for a in args)
    log_path = workspace / "logs" / log_name

    env_map = {"PATH": build_launchd_path(), "PYTHONUNBUFFERED": "1", "HOME": str(Path.home())}
    env_map.update(env or {})
    env_xml = "\n".join(
        f"    <key>{escape(k)}</key>\n    <string>{escape(v)}</string>" for k, v in env_map.items()
    )
    workdir_xml = (
        f"  <key>WorkingDirectory</key>\n  <string>{escape(str(app_dir))}</string>\n" if app_dir else ""
    )

    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>{escape(label)}</string>
  <key>ProgramArguments</key>
  <array>
{args_xml}
  </array>
{workdir_xml}  <key>EnvironmentVariables</key>
  <dict>
{env_xml}
  </dict>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>ThrottleInterval</key>
  <integer>15</integer>
  <key>StandardOutPath</key>
  <string>{escape(str(log_path))}</string>
  <key>StandardErrorPath</key>
  <string>{escape(str(log_path))}</string>
</dict>
</plist>
"""


def sync_app_code(repo_dir: Path, app_dir: Path) -> Path:
    """Copy the runnable code (no .git / tests) into the private workspace for launchd."""
    if app_dir.exists():
        shutil.rmtree(app_dir)
    shutil.copytree(repo_dir, app_dir, ignore=_SYNC_IGNORE)
    return app_dir


def _launchctl(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["launchctl", *args], capture_output=True, text=True, check=False)


def install_launchd(
    repo_dir: Path,
    workspace: Path,
    python_bin: str,
    with_ui: bool = True,
    ui_port: int = 8765,
    keep_awake: bool = True,
) -> List[str]:
    """Sync code, write LaunchAgent plists, and (re)load them. Returns human-readable report lines."""
    workspace = workspace.expanduser().resolve()
    (workspace / "logs").mkdir(parents=True, exist_ok=True)
    app_dir = sync_app_code(repo_dir.resolve(), workspace / "app")
    agents_dir = Path.home() / "Library" / "LaunchAgents"
    agents_dir.mkdir(parents=True, exist_ok=True)
    uid = os.getuid()

    components = [
        (DAEMON_LABEL, ["serve", "--platform", "feishu-user"], "daemon.log", keep_awake),
    ]
    if with_ui:
        components.append(
            (UI_LABEL, ["ui", "--host", "127.0.0.1", "--port", str(ui_port)], "ui.log", False)
        )

    report: List[str] = [f"Synced code -> {app_dir}"]
    for label, cli_args, log_name, awake in components:
        plist_path = agents_dir / f"{label}.plist"
        plist_path.write_text(
            render_launchd_plist(
                label=label,
                python_bin=python_bin,
                workspace=workspace,
                keep_awake=awake,
                app_dir=app_dir,
                cli_args=cli_args,
                log_name=log_name,
            ),
            encoding="utf-8",
        )
        _launchctl("bootout", f"gui/{uid}/{label}")
        res = _launchctl("bootstrap", f"gui/{uid}", str(plist_path))
        status = "loaded" if res.returncode == 0 else f"FAILED ({res.stderr.strip() or res.returncode})"
        report.append(f"{label}: {status} -> {plist_path} (log: {workspace / 'logs' / log_name})")
    return report


def uninstall_launchd() -> List[str]:
    uid = os.getuid()
    agents_dir = Path.home() / "Library" / "LaunchAgents"
    report: List[str] = []
    for label in (DAEMON_LABEL, UI_LABEL):
        _launchctl("bootout", f"gui/{uid}/{label}")
        plist_path = agents_dir / f"{label}.plist"
        if plist_path.exists():
            plist_path.unlink()
        report.append(f"{label}: unloaded")
    return report

"""macOS launchd daemon helper (with caffeinate keep-awake support for mobile remote work)."""

from __future__ import annotations

from pathlib import Path


def render_launchd_plist(
    label: str,
    python_bin: str,
    workspace: Path,
    keep_awake: bool = True,
) -> str:
    """Render a macOS LaunchAgent plist for running agent-hub in the background."""
    args = []
    if keep_awake:
        args.extend(["/usr/bin/caffeinate", "-i"])
    args.extend([python_bin, "-m", "cmd.cli", "--workspace", str(workspace), "serve", "--platform", "feishu-user"])
    args_xml = "\n".join(f"    <string>{a}</string>" for a in args)
    log_path = workspace / "logs" / "daemon.log"

    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>{label}</string>
  <key>ProgramArguments</key>
  <array>
{args_xml}
  </array>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>StandardOutPath</key>
  <string>{log_path}</string>
  <key>StandardErrorPath</key>
  <string>{log_path}</string>
</dict>
</plist>
"""

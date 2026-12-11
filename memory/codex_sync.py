"""Read-only incremental sync from primary `~/.codex/sessions/` into agent-hub memory.

Zero-pollution design:
- Strictly READ-ONLY on `~/.codex/` (never writes to primary Codex).
- Scans `~/.codex/sessions/**/*.jsonl` by file `mtime` (catches BOTH brand-new chats AND
  continued old conversations — Codex does NOT update `session_index.jsonl` on resume!).
- Extracts real `cwd`, latest user prompt, and `task_complete.last_agent_message` via O(1) tail read.
- Attributes to project bots by `cwd` -> `spec.project_dir` FIRST, then keywords/name fallback.
- Enforces a 200-line cap on `bots/<id>/memory/codex-sync.md` and refreshes SQLite FTS5.
"""

from __future__ import annotations

import datetime as _dt
import json
import sqlite3
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from config.loader import WorkspaceConfig
from core.types import BotSpec
from memory.store import MAX_MEMORY_LINES, MemoryStore

_NOISE_SUBSTRINGS = (
    "guardian review",
    "heartbeat",
    "orca",
    "memory upkeep",
    "context compaction",
    "auto-compact",
    "dry-run",
    "look around",
)


def is_noise_codex_thread(thread_name: str) -> bool:
    name = str(thread_name or "").strip()
    if len(name) <= 2:
        return True
    low = name.lower()
    return any(tok in low for tok in _NOISE_SUBSTRINGS)


def match_bot_for_thread(
    thread_name: str,
    bots: Dict[str, BotSpec],
    cwd: str = "",
) -> Optional[str]:
    """Match a Codex session to the best project bot: `cwd` gives a strong +10 bonus,
    and keywords/name break ties when multiple bots share the same project directory."""
    cwd_resolved = ""
    if cwd:
        try:
            cwd_resolved = str(Path(cwd).expanduser().resolve())
        except OSError:
            cwd_resolved = cwd

    low = f"{thread_name} {Path(cwd).name if cwd else ''}".lower()
    best_id: Optional[str] = None
    best_score = 0
    for bot_id, spec in bots.items():
        score = 0
        if cwd_resolved:
            try:
                proj_resolved = str(spec.project_dir.expanduser().resolve())
            except OSError:
                proj_resolved = str(spec.project_dir)
            if cwd_resolved == proj_resolved or cwd_resolved.startswith(proj_resolved + "/"):
                score += 10
        if spec.id.lower() in low and len(spec.id) >= 3:
            score += 2
        if spec.name and spec.name.lower() in low:
            score += 3
        proj_name = spec.project_dir.name.lower()
        if proj_name and len(proj_name) >= 3 and proj_name not in {"projects", "workspace", "desktop"}:
            if proj_name in low:
                score += 2
        for kw in spec.keywords:
            k = kw.strip().lower()
            if len(k) >= 2 and k in low:
                score += 2
        if score > best_score:
            best_score = score
            best_id = bot_id
    return best_id if best_score > 0 else None


def _ensure_sync_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS codex_synced_sessions (
            session_id TEXT PRIMARY KEY,
            bot_id TEXT NOT NULL,
            thread_name TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            synced_at TEXT NOT NULL
        )
        """
    )


def _format_local_date_time(updated_at: str) -> Tuple[str, str]:
    raw = str(updated_at or "").strip()
    if not raw:
        now = _dt.datetime.now().astimezone()
        return now.strftime("%Y-%m-%d"), now.strftime("%H:%M")
    try:
        dt = _dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
        local_dt = dt.astimezone()
        return local_dt.strftime("%Y-%m-%d"), local_dt.strftime("%H:%M")
    except ValueError:
        return raw[:10], raw[11:16] or "00:00"


def _append_unique_lines(path: Path, header: str, new_lines: List[str], max_lines: int = 0) -> int:
    if not new_lines:
        return 0
    path.parent.mkdir(parents=True, exist_ok=True)
    existing = path.read_text(encoding="utf-8") if path.exists() else header
    existing_lines = existing.splitlines()
    existing_set = {ln.strip() for ln in existing_lines if ln.strip()}
    to_add = [ln for ln in new_lines if ln.strip() not in existing_set]
    if not to_add:
        return 0
    combined = existing_lines + to_add
    if max_lines > 0 and len(combined) > max_lines:
        # Keep header (first 4 lines) + newest entries within max_lines
        head_lines = header.strip().splitlines()
        body_lines = [ln for ln in combined if ln not in head_lines]
        keep_n = max(10, max_lines - len(head_lines) - 1)
        combined = head_lines + [""] + body_lines[-keep_n:]
    path.write_text("\n".join(combined).rstrip() + "\n", encoding="utf-8")
    return len(to_add)


def _load_thread_titles(codex_home: Path) -> Dict[str, Tuple[str, str]]:
    """Load {session_id: (thread_name, updated_at)} from session_index.jsonl (read-only)."""
    index_path = codex_home / "session_index.jsonl"
    titles: Dict[str, Tuple[str, str]] = {}
    try:
        if not index_path.exists():
            return titles
        for line in index_path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            sid = str(obj.get("id", "")).strip()
            tname = str(obj.get("thread_name", "")).strip()
            upd = str(obj.get("updated_at", "")).strip()
            if sid and tname:
                prev = titles.get(sid)
                if prev is None or upd >= prev[1]:
                    titles[sid] = (tname, upd)
    except OSError:
        pass
    return titles


def _extract_rollout_summary(rollout_path: Path) -> Tuple[str, str, str, str]:
    """Read-only head+tail parse of a Codex rollout jsonl.

    Returns: (session_id, cwd, latest_user_snippet, latest_agent_snippet).
    """
    sid = ""
    cwd = ""
    user_snip = ""
    agent_snip = ""
    try:
        with open(rollout_path, "r", encoding="utf-8", errors="replace") as fh:
            first_line = fh.readline().strip()
        if first_line.startswith("{"):
            first_obj = json.loads(first_line)
            pl = first_obj.get("payload") if isinstance(first_obj.get("payload"), dict) else first_obj
            if isinstance(pl, dict):
                sid = str(pl.get("id") or pl.get("session_id") or "").strip()
                cwd = str(pl.get("cwd") or "").strip()

        size = rollout_path.stat().st_size
        with open(rollout_path, "rb") as fh:
            if size > 131072:
                fh.seek(size - 131072)
            tail = fh.read().decode("utf-8", errors="replace")
    except (OSError, json.JSONDecodeError):
        return sid, cwd, user_snip, agent_snip

    for line in reversed(tail.splitlines()):
        line = line.strip()
        if not line or not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        otype = str(obj.get("type", ""))
        pl = obj.get("payload") if isinstance(obj.get("payload"), dict) else obj
        if not isinstance(pl, dict):
            continue
        ptype = str(pl.get("type", ""))

        if not cwd and otype == "turn_context" and pl.get("cwd"):
            cwd = str(pl["cwd"]).strip()

        if not agent_snip and otype == "event_msg" and ptype == "task_complete" and pl.get("last_agent_message"):
            clean = " ".join(str(pl["last_agent_message"]).split()).strip()
            if clean:
                agent_snip = clean[:160]

        if not user_snip:
            role = str(pl.get("role") or obj.get("role") or "").lower()
            if (
                (otype == "response_item" and ptype == "message" and role == "user")
                or ptype == "user_message"
                or otype == "user_message"
            ):
                msg = pl.get("message") or pl.get("text") or ""
                if not msg and isinstance(pl.get("content"), list):
                    parts = [
                        str(c.get("text", ""))
                        for c in pl["content"]
                        if isinstance(c, dict) and c.get("text")
                    ]
                    msg = " ".join(parts)
                clean = " ".join(str(msg).split()).strip()
                # Skip huge injected AGENTS/context preambles
                if clean and not clean.startswith("# AGENTS") and not clean.startswith("<environment_context>") and len(clean) >= 2:
                    user_snip = clean[:100]

        if cwd and user_snip and agent_snip:
            break

    return sid, cwd, user_snip, agent_snip


def sync_codex_sessions(
    cfg: WorkspaceConfig,
    codex_home: Optional[Path] = None,
    max_new: int = 200,
    lookback_days: int = 7,
) -> Dict[str, int]:
    """Incrementally sync new & continued Codex sessions by scanning both rollout mtimes and session_index."""
    resolved_codex_home = (codex_home or (Path.home() / ".codex")).expanduser()
    titles = _load_thread_titles(resolved_codex_home)

    # Candidate map: session_id -> (updated_at_iso, thread_name, rollout_path_or_None)
    candidates_map: Dict[str, Tuple[str, str, Optional[Path]]] = {}
    for sid, (tname, upd) in titles.items():
        if not is_noise_codex_thread(tname):
            candidates_map[sid] = (upd, tname, None)

    # Scan rollout files modified within `lookback_days` so continued old threads are ALWAYS caught
    sessions_dir = resolved_codex_home / "sessions"
    cutoff_ts = time.time() - lookback_days * 86400
    try:
        if sessions_dir.exists():
            for rpath in sessions_dir.rglob("*.jsonl"):
                try:
                    mtime = rpath.stat().st_mtime
                except OSError:
                    continue
                if mtime < cutoff_ts:
                    continue
                mtime_iso = _dt.datetime.fromtimestamp(mtime, tz=_dt.timezone.utc).isoformat(timespec="seconds")
                # Quick session_id guess from filename suffix (UUID is last 36 chars of stem, or matches known title sid)
                stem = rpath.stem
                if len(stem) >= 36 and stem[-36:].count("-") == 4:
                    sid_guess = stem[-36:]
                else:
                    matched_known = next((k for k in titles if stem.endswith(k)), None)
                    sid_guess = matched_known or stem
                tname = titles.get(sid_guess, ("", ""))[0]
                if tname and is_noise_codex_thread(tname):
                    continue
                prev = candidates_map.get(sid_guess)
                if prev is None or mtime_iso >= prev[0]:
                    candidates_map[sid_guess] = (mtime_iso, tname, rpath)
    except OSError:
        pass

    if not candidates_map:
        return {"scanned": 0, "synced": 0, "matched_bots": 0}

    cfg.state_db_path.parent.mkdir(parents=True, exist_ok=True)
    now_iso = _dt.datetime.now().astimezone().isoformat(timespec="seconds")

    new_entries: List[Tuple[str, str, str, str, str]] = []  # (sid, bot_id, display_line, updated_at, raw_summary)
    with sqlite3.connect(cfg.state_db_path) as conn:
        _ensure_sync_table(conn)
        existing_updated: Dict[str, str] = {
            str(row[0]): str(row[1])
            for row in conn.execute("SELECT session_id, updated_at FROM codex_synced_sessions").fetchall()
        }
        pending = [
            (upd, sid, tname, rpath)
            for sid, (upd, tname, rpath) in candidates_map.items()
            if sid not in existing_updated or upd > existing_updated[sid]
        ]
        pending.sort(key=lambda x: x[0])

        for upd, sid, tname, rpath in pending[-max_new:]:
            cwd = ""
            user_snip = ""
            agent_snip = ""
            if rpath is not None:
                parsed_sid, cwd, user_snip, agent_snip = _extract_rollout_summary(rpath)
                if parsed_sid:
                    sid = parsed_sid
                    if not tname and sid in titles:
                        tname = titles[sid][0]
            if tname and is_noise_codex_thread(tname):
                continue
            if not tname and not user_snip and not agent_snip:
                continue

            match_text = f"{tname} {user_snip} {agent_snip}"
            bot_id = match_bot_for_thread(match_text, cfg.bots, cwd=cwd) or "master"
            cwd_tag = f"[{Path(cwd).name}] " if cwd else ""
            base_title = tname or user_snip[:40]
            parts = [f"{cwd_tag}{base_title}"]
            if user_snip and user_snip not in base_title:
                parts.append(f"问:{user_snip}")
            if agent_snip:
                parts.append(f"结:{agent_snip}")
            summary = "｜".join(parts)

            new_entries.append((sid, bot_id, summary, upd, summary))
            conn.execute(
                """
                INSERT OR REPLACE INTO codex_synced_sessions
                    (session_id, bot_id, thread_name, updated_at, synced_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (sid, bot_id, summary[:300], upd, now_iso),
            )
        conn.commit()

    if not new_entries:
        return {"scanned": len(candidates_map), "synced": 0, "matched_bots": 0}

    master_lines: List[str] = []
    bot_lines: Dict[str, List[str]] = {}
    for _sid, bot_id, summary, upd, _ in new_entries:
        d_str, t_str = _format_local_date_time(upd)
        tag = f"[{bot_id}] " if bot_id != "master" else ""
        master_lines.append(f"- [{d_str} {t_str}] {tag}{summary}")
        if bot_id != "master" and bot_id in cfg.bots:
            bot_lines.setdefault(bot_id, []).append(f"- [{d_str} {t_str}] {summary}")

    master_archive = cfg.master_dir / "memory" / "codex-history-archive.md"
    _append_unique_lines(
        master_archive,
        header="# Master Brain · 主 Codex 会话同步档案\n\n> 由 agent-hub 只读增量同步，零 Token 消耗。\n\n",
        new_lines=master_lines,
    )

    matched_bots = 0
    for bot_id, lines in bot_lines.items():
        bot_sync_file = cfg.bots_dir / bot_id / "memory" / "codex-sync.md"
        added = _append_unique_lines(
            bot_sync_file,
            header=f"# {cfg.bots[bot_id].name} · 主 Codex 增量同步记录\n\n> 记录用户直接在主 Codex 中完成的本项目相关更新（上限 200 行）。\n\n",
            new_lines=lines,
            max_lines=MAX_MEMORY_LINES,
        )
        if added > 0:
            matched_bots += 1

    MemoryStore(cfg).reindex_fts()
    return {"scanned": len(candidates_map), "synced": len(new_entries), "matched_bots": matched_bots}


def read_recent_codex_sync(cfg: WorkspaceConfig, bot_id: str, limit: int = 12) -> str:
    """Return the latest synced direct-Codex update lines for a project bot (empty string if none)."""
    sync_file = cfg.bots_dir / bot_id / "memory" / "codex-sync.md"
    if not sync_file.exists():
        return ""
    bullet_lines = [
        ln for ln in sync_file.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip().startswith("- ")
    ]
    if not bullet_lines:
        return ""
    return "\n".join(bullet_lines[-limit:])


def list_codex_sessions_for_date(cfg: WorkspaceConfig, target_date: str) -> List[Dict[str, str]]:
    """Return synced direct-Codex sessions whose local date matches `target_date` (YYYY-MM-DD)."""
    if not cfg.state_db_path.exists():
        return []
    results: List[Dict[str, str]] = []
    with sqlite3.connect(cfg.state_db_path) as conn:
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(
                "SELECT session_id, bot_id, thread_name, updated_at FROM codex_synced_sessions ORDER BY updated_at ASC"
            ).fetchall()
        except sqlite3.OperationalError:
            return []
    for r in rows:
        d_str, t_str = _format_local_date_time(r["updated_at"])
        if d_str == target_date:
            results.append(
                {
                    "session_id": str(r["session_id"]),
                    "bot_id": str(r["bot_id"]),
                    "thread_name": str(r["thread_name"]),
                    "time": t_str,
                }
            )
    return results

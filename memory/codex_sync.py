"""Read-only incremental sync from primary `~/.codex/session_index.jsonl` into agent-hub memory.

Zero-pollution design:
- Strictly READ-ONLY on `~/.codex/session_index.jsonl` (never writes to primary Codex).
- Zero LLM token cost during periodic sync: pure local rule-based attribution + SQLite FTS5 reindex.
- Automatically attributes new Codex sessions to matching project bots (`bots/<id>/memory/codex-sync.md`)
  and appends to Master Brain archive (`master/memory/codex-history-archive.md`).
- Records synced sessions in `state.db` (`codex_synced_sessions`) so Daily Work Recap automatically
  includes work done directly in Codex without @mentioning the bot.
"""

from __future__ import annotations

import datetime as _dt
import json
import sqlite3
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from config.loader import WorkspaceConfig
from core.types import BotSpec
from memory.store import MemoryStore

_NOISE_SUBSTRINGS = (
    "guardian review",
    "heartbeat",
    "orca",
    "memory upkeep",
    "context compaction",
    "auto-compact",
    "dry-run",
)


def is_noise_codex_thread(thread_name: str) -> bool:
    name = str(thread_name or "").strip()
    if len(name) <= 2:
        return True
    low = name.lower()
    return any(tok in low for tok in _NOISE_SUBSTRINGS)


def match_bot_for_thread(thread_name: str, bots: Dict[str, BotSpec]) -> Optional[str]:
    """Match a Codex session thread title to the best registered project bot (or None for master-only)."""
    low = thread_name.lower()
    best_id: Optional[str] = None
    best_score = 0
    for bot_id, spec in bots.items():
        score = 0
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


def _append_unique_lines(path: Path, header: str, new_lines: List[str]) -> int:
    if not new_lines:
        return 0
    path.parent.mkdir(parents=True, exist_ok=True)
    existing = path.read_text(encoding="utf-8") if path.exists() else header
    existing_set = {ln.strip() for ln in existing.splitlines() if ln.strip()}
    to_add = [ln for ln in new_lines if ln.strip() not in existing_set]
    if not to_add:
        return 0
    if not existing.endswith("\n"):
        existing += "\n"
    path.write_text(existing + "\n".join(to_add) + "\n", encoding="utf-8")
    return len(to_add)


def _extract_latest_user_snippet(codex_home: Path, session_id: str, max_chars: int = 120) -> str:
    """Read-only tail scan of `~/.codex/sessions/.../*<session_id>*.jsonl` for the latest user prompt."""
    sessions_dir = codex_home / "sessions"
    try:
        if not sessions_dir.exists():
            return ""
        matches = list(sessions_dir.rglob(f"*{session_id}*.jsonl"))
        if not matches:
            return ""
        target = matches[-1]
        # Read only the tail (last 64 KB) for O(1) speed even on huge sessions
        size = target.stat().st_size
        with open(target, "rb") as fh:
            if size > 65536:
                fh.seek(size - 65536)
            tail = fh.read().decode("utf-8", errors="replace")
    except OSError:
        return ""

    for line in reversed(tail.splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else obj
        if not isinstance(payload, dict):
            continue
        # Match user message records in Codex rollout jsonl
        role = str(payload.get("role") or obj.get("role") or "").lower()
        ptype = str(payload.get("type") or obj.get("type") or "").lower()
        if role == "user" or ptype == "user_message":
            msg = payload.get("message") or payload.get("text") or ""
            if not msg and isinstance(payload.get("content"), list):
                parts = [
                    str(c.get("text", ""))
                    for c in payload["content"]
                    if isinstance(c, dict) and c.get("text")
                ]
                msg = " ".join(parts)
            clean = " ".join(str(msg).split()).strip()
            if clean and not clean.startswith("#") and len(clean) >= 2:
                return clean[:max_chars]
    return ""


def sync_codex_sessions(
    cfg: WorkspaceConfig,
    codex_home: Optional[Path] = None,
    max_new: int = 200,
) -> Dict[str, int]:
    """Incrementally sync BOTH new AND continued (updated_at changed) sessions from `~/.codex/session_index.jsonl`."""
    resolved_codex_home = (codex_home or (Path.home() / ".codex")).expanduser()
    index_path = resolved_codex_home / "session_index.jsonl"
    try:
        if not index_path.exists():
            return {"scanned": 0, "synced": 0, "matched_bots": 0}
        raw_lines = index_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return {"scanned": 0, "synced": 0, "matched_bots": 0}

    cfg.state_db_path.parent.mkdir(parents=True, exist_ok=True)
    now_iso = _dt.datetime.now().astimezone().isoformat(timespec="seconds")

    # Deduplicate by session id (keep latest updated_at entry in jsonl)
    latest_by_id: Dict[str, dict] = {}
    for line in raw_lines:
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        sid = str(obj.get("id", "")).strip()
        tname = str(obj.get("thread_name", "")).strip()
        if not sid or is_noise_codex_thread(tname):
            continue
        prev = latest_by_id.get(sid)
        if prev is None or str(obj.get("updated_at", "")) >= str(prev.get("updated_at", "")):
            latest_by_id[sid] = obj

    new_entries: List[Tuple[str, str, str, str, str]] = []  # (sid, bot_id, thread_name, updated_at, snippet)
    with sqlite3.connect(cfg.state_db_path) as conn:
        _ensure_sync_table(conn)
        existing_updated: Dict[str, str] = {
            str(row[0]): str(row[1])
            for row in conn.execute("SELECT session_id, updated_at FROM codex_synced_sessions").fetchall()
        }
        # Sync if brand-new OR if an existing session was continued (`updated_at` advanced)
        candidates = [
            obj
            for sid, obj in latest_by_id.items()
            if sid not in existing_updated or str(obj.get("updated_at", "")).strip() > existing_updated[sid]
        ]
        candidates.sort(key=lambda x: str(x.get("updated_at", "")))
        for obj in candidates[-max_new:]:
            sid = str(obj["id"]).strip()
            tname = str(obj["thread_name"]).strip()
            upd = str(obj.get("updated_at", "")).strip()
            is_continued = sid in existing_updated
            snippet = _extract_latest_user_snippet(resolved_codex_home, sid) if is_continued else ""
            bot_id = match_bot_for_thread(f"{tname} {snippet}", cfg.bots) or "master"
            new_entries.append((sid, bot_id, tname, upd, snippet))
            conn.execute(
                """
                INSERT OR REPLACE INTO codex_synced_sessions
                    (session_id, bot_id, thread_name, updated_at, synced_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (sid, bot_id, f"{tname}｜{snippet}" if snippet else tname, upd, now_iso),
            )
        conn.commit()

    if not new_entries:
        return {"scanned": len(latest_by_id), "synced": 0, "matched_bots": 0}

    master_lines: List[str] = []
    bot_lines: Dict[str, List[str]] = {}
    for _sid, bot_id, tname, upd, snippet in new_entries:
        d_str, t_str = _format_local_date_time(upd)
        tag = f"[{bot_id}] " if bot_id != "master" else ""
        detail = f"{tname}（续聊：{snippet}）" if snippet else tname
        master_lines.append(f"- [{d_str} {t_str}] {tag}{detail}")
        if bot_id != "master" and bot_id in cfg.bots:
            bot_lines.setdefault(bot_id, []).append(f"- [{d_str} {t_str}] {detail}")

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
            header=f"# {cfg.bots[bot_id].name} · 主 Codex 增量同步记录\n\n> 记录用户直接在主 Codex 中完成的本项目相关对话。\n\n",
            new_lines=lines,
        )
        if added > 0:
            matched_bots += 1

    MemoryStore(cfg).reindex_fts()
    return {"scanned": len(latest_by_id), "synced": len(new_entries), "matched_bots": matched_bots}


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

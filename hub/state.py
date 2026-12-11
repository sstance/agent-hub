"""SQLite state store for message deduplication, 15s burst coalescing, and task ledger."""

from __future__ import annotations

import datetime as _dt
import sqlite3
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional

_WRITE_LOCK = threading.RLock()


@dataclass
class TaskRecord:
    task_id: str
    platform: str
    source_chat_id: str
    source_message_id: str
    thread_id: str
    sender_name: str
    raw_text: str
    bot_id: str
    confidence: float
    status: str  # pending_confirm | running | awaiting_delivery | delivered | cancelled | failed
    draft_reply: str
    created_at: str
    updated_at: str


class HubStateStore:
    """Lightweight stdlib SQLite ledger for multi-chat / multi-project orchestration."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            try:
                conn.execute("PRAGMA journal_mode=WAL")
            except sqlite3.OperationalError:
                pass
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS processed_messages (
                    message_id TEXT PRIMARY KEY,
                    chat_id TEXT NOT NULL,
                    seen_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS chat_cursors (
                    chat_id TEXT PRIMARY KEY,
                    last_ts INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS known_bot_chats (
                    chat_id TEXT PRIMARY KEY,
                    name TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'seen',
                    seen_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS chat_history (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id TEXT NOT NULL,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS chat_sessions (
                    chat_id TEXT NOT NULL,
                    bot_id TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    biz_date TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (chat_id, bot_id)
                );

                CREATE TABLE IF NOT EXISTS tasks (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id TEXT UNIQUE NOT NULL,
                    platform TEXT NOT NULL,
                    source_chat_id TEXT NOT NULL,
                    source_message_id TEXT NOT NULL,
                    thread_id TEXT NOT NULL,
                    sender_name TEXT NOT NULL,
                    raw_text TEXT NOT NULL,
                    bot_id TEXT NOT NULL,
                    confidence REAL NOT NULL,
                    status TEXT NOT NULL,
                    draft_reply TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )

    def is_processed(self, message_id: str) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM processed_messages WHERE message_id = ?", (message_id,)
            ).fetchone()
            return row is not None

    def mark_processed(self, message_id: str, chat_id: str) -> None:
        now = _dt.datetime.now().isoformat(timespec="seconds")
        with self._connect() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO processed_messages (message_id, chat_id, seen_at) VALUES (?, ?, ?)",
                (message_id, chat_id, now),
            )

    def try_claim_message(self, message_id: str, chat_id: str) -> bool:
        """Atomically mark a message as processed; returns False if it was already claimed."""
        now = _dt.datetime.now().isoformat(timespec="seconds")
        with _WRITE_LOCK, self._connect() as conn:
            cur = conn.execute(
                "INSERT OR IGNORE INTO processed_messages (message_id, chat_id, seen_at) VALUES (?, ?, ?)",
                (message_id, chat_id, now),
            )
            return cur.rowcount > 0

    def get_cursor(self, chat_id: str) -> Optional[int]:
        with self._connect() as conn:
            row = conn.execute("SELECT last_ts FROM chat_cursors WHERE chat_id = ?", (chat_id,)).fetchone()
            return int(row["last_ts"]) if row else None

    def set_cursor(self, chat_id: str, ts: int) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO chat_cursors (chat_id, last_ts) VALUES (?, ?)
                ON CONFLICT(chat_id) DO UPDATE SET last_ts = MAX(last_ts, excluded.last_ts)
                """,
                (chat_id, int(ts)),
            )

    def create_task(
        self,
        platform: str,
        source_chat_id: str,
        source_message_id: str,
        thread_id: str,
        sender_name: str,
        raw_text: str,
        bot_id: str,
        confidence: float,
        status: str = "pending_confirm",
    ) -> TaskRecord:
        now = _dt.datetime.now().isoformat(timespec="seconds")
        with _WRITE_LOCK, self._connect() as conn:
            cur = conn.execute("SELECT COALESCE(MAX(seq), 0) + 1 AS next_seq FROM tasks")
            next_seq = int(cur.fetchone()["next_seq"])
            task_id = f"T{next_seq:03d}"
            conn.execute(
                """
                INSERT INTO tasks (
                    task_id, platform, source_chat_id, source_message_id, thread_id,
                    sender_name, raw_text, bot_id, confidence, status, draft_reply,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', ?, ?)
                """,
                (
                    task_id,
                    platform,
                    source_chat_id,
                    source_message_id,
                    thread_id,
                    sender_name,
                    raw_text,
                    bot_id,
                    confidence,
                    status,
                    now,
                    now,
                ),
            )
        return self.get_task(task_id)  # type: ignore[return-value]

    def get_task(self, task_id: str) -> Optional[TaskRecord]:
        tid = task_id.upper().lstrip("#")
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (tid,)).fetchone()
            if not row:
                return None
            return TaskRecord(
                task_id=row["task_id"],
                platform=row["platform"],
                source_chat_id=row["source_chat_id"],
                source_message_id=row["source_message_id"],
                thread_id=row["thread_id"],
                sender_name=row["sender_name"],
                raw_text=row["raw_text"],
                bot_id=row["bot_id"],
                confidence=float(row["confidence"]),
                status=row["status"],
                draft_reply=row["draft_reply"],
                created_at=row["created_at"],
                updated_at=row["updated_at"],
            )

    def update_task(
        self,
        task_id: str,
        *,
        status: Optional[str] = None,
        bot_id: Optional[str] = None,
        draft_reply: Optional[str] = None,
    ) -> TaskRecord:
        tid = task_id.upper().lstrip("#")
        now = _dt.datetime.now().isoformat(timespec="seconds")
        fields = ["updated_at = ?"]
        vals: list = [now]
        if status is not None:
            fields.append("status = ?")
            vals.append(status)
        if bot_id is not None:
            fields.append("bot_id = ?")
            vals.append(bot_id)
        if draft_reply is not None:
            fields.append("draft_reply = ?")
            vals.append(draft_reply)
        vals.append(tid)
        with self._connect() as conn:
            conn.execute(f"UPDATE tasks SET {', '.join(fields)} WHERE task_id = ?", vals)
        rec = self.get_task(tid)
        if not rec:
            raise KeyError(f"Task '{tid}' not found")
        return rec

    def list_tasks(self, status: Optional[str] = None, limit: int = 20) -> List[TaskRecord]:
        with self._connect() as conn:
            if status:
                rows = conn.execute(
                    "SELECT * FROM tasks WHERE status = ? ORDER BY seq DESC LIMIT ?", (status, limit)
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM tasks ORDER BY seq DESC LIMIT ?", (limit,)).fetchall()
        return [
            TaskRecord(
                task_id=r["task_id"],
                platform=r["platform"],
                source_chat_id=r["source_chat_id"],
                source_message_id=r["source_message_id"],
                thread_id=r["thread_id"],
                sender_name=r["sender_name"],
                raw_text=r["raw_text"],
                bot_id=r["bot_id"],
                confidence=float(r["confidence"]),
                status=r["status"],
                draft_reply=r["draft_reply"],
                created_at=r["created_at"],
                updated_at=r["updated_at"],
            )
            for r in rows
        ]

    def append_chat_turn(self, chat_id: str, role: str, content: str) -> None:
        now = _dt.datetime.now().isoformat(timespec="seconds")
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO chat_history (chat_id, role, content, created_at) VALUES (?, ?, ?, ?)",
                (chat_id, role, content[:4000], now),
            )

    def get_recent_history(self, chat_id: str, limit: int = 10) -> List[tuple]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT role, content, created_at FROM chat_history WHERE chat_id = ? ORDER BY seq DESC LIMIT ?",
                (chat_id, limit),
            ).fetchall()
        return [(r["role"], r["content"], r["created_at"]) for r in reversed(rows)]

    def format_recent_history(self, chat_id: str, limit: int = 10, max_chars: int = 4000) -> str:
        turns = self.get_recent_history(chat_id, limit=limit)
        if not turns:
            return ""
        lines: List[str] = []
        for role, content, ts in turns:
            label = "用户" if role == "user" else "助手"
            lines.append(f"[{ts}] {label}: {content.strip()}")
        joined = "\n\n".join(lines)
        if len(joined) > max_chars:
            joined = "...(更早对话已省略)\n\n" + joined[-max_chars:]
        return joined

    def clear_chat_history(self, chat_id: str) -> int:
        with _WRITE_LOCK, self._connect() as conn:
            cur = conn.execute("DELETE FROM chat_history WHERE chat_id = ?", (chat_id,))
            conn.execute("DELETE FROM chat_sessions WHERE chat_id = ?", (chat_id,))
            return int(cur.rowcount)

    # ---------- Per-chat resumable CLI session mapping (auto-rotates daily) ----------
    def get_chat_session(self, chat_id: str, bot_id: str, biz_date: Optional[str] = None) -> Optional[str]:
        today = biz_date or _dt.date.today().isoformat()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT session_id, biz_date FROM chat_sessions WHERE chat_id = ? AND bot_id = ?",
                (chat_id, bot_id),
            ).fetchone()
            if not row or str(row["biz_date"]) != today:
                return None
            return str(row["session_id"])

    def set_chat_session(self, chat_id: str, bot_id: str, session_id: str, biz_date: Optional[str] = None) -> None:
        if not session_id:
            return
        today = biz_date or _dt.date.today().isoformat()
        now = _dt.datetime.now().isoformat(timespec="seconds")
        with _WRITE_LOCK, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO chat_sessions (chat_id, bot_id, session_id, biz_date, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(chat_id, bot_id) DO UPDATE SET
                    session_id = excluded.session_id,
                    biz_date = excluded.biz_date,
                    updated_at = excluded.updated_at
                """,
                (chat_id, bot_id, session_id, today, now),
            )

    def clear_chat_sessions(self, chat_id: str) -> int:
        with _WRITE_LOCK, self._connect() as conn:
            cur = conn.execute("DELETE FROM chat_sessions WHERE chat_id = ?", (chat_id,))
            return int(cur.rowcount)

    def has_any_known_bot_chats(self) -> bool:
        with self._connect() as conn:
            row = conn.execute("SELECT 1 FROM known_bot_chats LIMIT 1").fetchone()
            return row is not None

    def is_known_bot_chat(self, chat_id: str) -> bool:
        with self._connect() as conn:
            row = conn.execute("SELECT 1 FROM known_bot_chats WHERE chat_id = ?", (chat_id,)).fetchone()
            return row is not None

    def mark_known_bot_chat(self, chat_id: str, name: str = "", status: str = "seen") -> None:
        now = _dt.datetime.now().isoformat(timespec="seconds")
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO known_bot_chats (chat_id, name, status, seen_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(chat_id) DO UPDATE SET name=excluded.name, status=excluded.status
                """,
                (chat_id, name, status, now),
            )

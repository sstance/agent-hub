"""Handoff-Ready Layered Markdown Memory + SQLite FTS5 Recall Index.

Design (synthesizing Orca Bots + Mem0 + Letta + OpenClaw):
- Model-agnostic handoff files per bot (`bots/<id>/`):
    * `SOUL.md`          : Hard rules & persona boundaries (loaded in full).
    * `MEMORY.md`        : Current State of Truth, HARD-CAPPED at 200 lines (O(1) token budget).
    * `memory/<topic>.md`: Deep topic files & overflow archives (0 tokens by default; recalled on demand).
- Master Brain (`master/`):
    * `SOUL.md`          : Global coordinator rules.
    * `MEMORY.md`        : Master-level facts & owner corrections (CRUD upsert/delete, <=200 lines).
    * `INDEX.md`         : Auto-derived compact summary of all `bots/*/MEMORY.md`.
- Recall Index:
    * SQLite FTS5 (BM25) + CJK-safe fallback indexing all Markdown memory files for instant on-demand recall.
"""

from __future__ import annotations

import datetime as _dt
import re
import sqlite3
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from config.loader import WorkspaceConfig


MAX_MEMORY_LINES = 200


@dataclass
class MemoryHit:
    source: str
    snippet: str
    score: float


class MemoryStore:
    def __init__(self, cfg: WorkspaceConfig) -> None:
        self.cfg = cfg
        self._init_fts()

    # ------------------------------------------------------------------
    # Paths
    # ------------------------------------------------------------------
    def bot_dir(self, bot_id: str) -> Path:
        if bot_id == "master":
            return self.cfg.master_dir
        return self.cfg.bots_dir / bot_id

    def bot_memory_path(self, bot_id: str) -> Path:
        return self.bot_dir(bot_id) / "MEMORY.md"

    def bot_soul_path(self, bot_id: str) -> Path:
        return self.bot_dir(bot_id) / "SOUL.md"

    def bot_spec_doc_path(self, bot_id: str) -> Path:
        return self.cfg.bots_dir / bot_id / "BOT.md"

    def bot_topics_dir(self, bot_id: str) -> Path:
        return self.bot_dir(bot_id) / "memory"

    # ------------------------------------------------------------------
    # Reads (with O(1) 200-line cap)
    # ------------------------------------------------------------------
    def read_soul(self, bot_id: str) -> str:
        p = self.bot_soul_path(bot_id)
        return p.read_text(encoding="utf-8") if p.exists() else ""

    def read_bot_memory(self, bot_id: str) -> str:
        p = self.bot_memory_path(bot_id)
        return p.read_text(encoding="utf-8") if p.exists() else ""

    def read_bot_memory_capped(
        self,
        bot_id: str,
        max_lines: int = MAX_MEMORY_LINES,
    ) -> Tuple[str, int, int]:
        """Return (capped_markdown, total_lines, omitted_lines) to enforce O(1) prompt budget."""
        raw = self.read_bot_memory(bot_id)
        if not raw:
            return "", 0, 0
        lines = raw.splitlines()
        total = len(lines)
        if total <= max_lines:
            return raw, total, 0
        omitted = total - max_lines
        head = "\n".join(lines[:max_lines])
        note = (
            f"\n\n_(Truncated to {max_lines}/{total} lines to keep prompt O(1); "
            f"{omitted} more lines exist. Use `search_memory` or inspect `memory/*.md` if needed.)_"
        )
        return head + note, total, omitted

    # ------------------------------------------------------------------
    # Writes: Append, Mem0-style CRUD Upsert/Delete, Topic Archive
    # ------------------------------------------------------------------
    def append_bot_memory(
        self,
        bot_id: str,
        note: str,
        section: str = "Domain Rules & Pitfalls",
        auto_git_commit: bool = False,
    ) -> Path:
        """Append a dated learning to a bot's (or master's) MEMORY.md, enforce 200-line cap, and reindex."""
        p = self.bot_memory_path(bot_id)
        p.parent.mkdir(parents=True, exist_ok=True)
        stamp = _dt.datetime.now().strftime("%Y-%m-%d")
        entry = f"- [{stamp}] {note.strip()}"

        if not p.exists():
            content = f"# Memory · {bot_id}\n\n## {section}\n{entry}\n"
        else:
            content = p.read_text(encoding="utf-8")
            header = f"## {section}"
            if header in content:
                parts = content.split(header, 1)
                after = parts[1]
                lines = after.splitlines()
                insert_at = 1 if lines else 0
                lines.insert(insert_at, entry)
                content = parts[0] + header + "\n".join(lines) + ("\n" if not after.endswith("\n") else "")
            else:
                content = content.rstrip() + f"\n\n{header}\n{entry}\n"

        p.write_text(content, encoding="utf-8")
        self.archive_overflow(bot_id)
        self.rebuild_master_index()
        self.reindex_fts()
        if auto_git_commit:
            self._git_commit_if_repo(f"memory({bot_id}): update MEMORY.md and master/INDEX.md")
        return p

    def upsert_fact(
        self,
        bot_id: str,
        key: str,
        value: str,
        section: str = "Current Facts & Mappings",
    ) -> Tuple[Path, str]:
        """Mem0-style CRUD upsert: overwrite existing `**key**: ...` line in-place or insert new."""
        p = self.bot_memory_path(bot_id)
        p.parent.mkdir(parents=True, exist_ok=True)
        stamp = _dt.datetime.now().strftime("%Y-%m-%d")
        clean_key = key.strip()
        new_line = f"- [{stamp}] **{clean_key}**: {value.strip()}"

        if not p.exists():
            p.write_text(f"# Memory · {bot_id}\n\n## {section}\n{new_line}\n", encoding="utf-8")
            self.rebuild_master_index()
            self.reindex_fts()
            return p, "added"

        lines = p.read_text(encoding="utf-8").splitlines()
        pattern = re.compile(rf"^\s*-\s*(?:\[\d{{4}}-\d{{2}}-\d{{2}}\]\s*)?\*\*{re.escape(clean_key)}\*\*\s*[:：]", re.I)
        replaced = False
        new_lines: List[str] = []
        for ln in lines:
            if pattern.match(ln):
                if not replaced:
                    new_lines.append(new_line)
                    replaced = True
                # Drop any duplicate old entries for the same key
            else:
                new_lines.append(ln)

        if replaced:
            p.write_text("\n".join(new_lines).rstrip() + "\n", encoding="utf-8")
            action = "updated"
        else:
            content = "\n".join(new_lines)
            header = f"## {section}"
            if header in content:
                parts = content.split(header, 1)
                after_lines = parts[1].splitlines()
                insert_at = 1 if after_lines else 0
                after_lines.insert(insert_at, new_line)
                content = parts[0] + header + "\n".join(after_lines)
            else:
                content = content.rstrip() + f"\n\n{header}\n{new_line}"
            p.write_text(content.rstrip() + "\n", encoding="utf-8")
            action = "added"

        self.archive_overflow(bot_id)
        self.rebuild_master_index()
        self.reindex_fts()
        return p, action

    def delete_fact(self, bot_id: str, key: str) -> bool:
        """Delete an outdated or contradicted `**key**: ...` fact from MEMORY.md."""
        p = self.bot_memory_path(bot_id)
        if not p.exists():
            return False
        clean_key = key.strip()
        pattern = re.compile(rf"^\s*-\s*(?:\[\d{{4}}-\d{{2}}-\d{{2}}\]\s*)?\*\*{re.escape(clean_key)}\*\*\s*[:：]", re.I)
        lines = p.read_text(encoding="utf-8").splitlines()
        kept = [ln for ln in lines if not pattern.match(ln)]
        if len(kept) == len(lines):
            return False
        p.write_text("\n".join(kept).rstrip() + "\n", encoding="utf-8")
        self.rebuild_master_index()
        self.reindex_fts()
        return True

    def write_topic_memory(self, bot_id: str, topic: str, content: str) -> Path:
        """Store granular notes in `memory/<topic>.md` and link a 1-line pointer in MEMORY.md."""
        slug = re.sub(r"[^a-zA-Z0-9_\u4e00-\u9fff-]+", "-", topic.strip()).strip("-") or "notes"
        tdir = self.bot_topics_dir(bot_id)
        tdir.mkdir(parents=True, exist_ok=True)
        tpath = tdir / f"{slug}.md"
        tpath.write_text(content.rstrip() + "\n", encoding="utf-8")
        self.upsert_fact(bot_id, f"topic:{slug}", f"See `memory/{slug}.md`", section="Topic Files")
        return tpath

    def archive_overflow(self, bot_id: str, max_lines: int = MAX_MEMORY_LINES) -> int:
        """Keep MEMORY.md <= max_lines by archiving tail overflow into `memory/archive-YYYY-MM.md`."""
        p = self.bot_memory_path(bot_id)
        if not p.exists():
            return 0
        lines = p.read_text(encoding="utf-8").splitlines()
        if len(lines) <= max_lines:
            return 0

        keep_count = max(20, max_lines - 4)
        kept = lines[:keep_count]
        overflow = lines[keep_count:]

        month_tag = _dt.datetime.now().strftime("%Y-%m")
        tdir = self.bot_topics_dir(bot_id)
        tdir.mkdir(parents=True, exist_ok=True)
        arch_path = tdir / f"archive-{month_tag}.md"
        existing_arch = arch_path.read_text(encoding="utf-8") if arch_path.exists() else f"# Archived Memory ({month_tag})\n\n"
        arch_path.write_text(existing_arch.rstrip() + "\n\n" + "\n".join(overflow) + "\n", encoding="utf-8")

        pointer = f"- [{_dt.datetime.now().strftime('%Y-%m-%d')}] **archive:{month_tag}**: Overflow archived to `memory/archive-{month_tag}.md`"
        if pointer not in kept:
            kept.append("")
            kept.append(pointer)
        p.write_text("\n".join(kept).rstrip() + "\n", encoding="utf-8")
        return len(overflow)

    # ------------------------------------------------------------------
    # Master Index & Catalog
    # ------------------------------------------------------------------
    def rebuild_master_index(self) -> Path:
        """Auto-derive compact `master/INDEX.md` from all `bots/*/MEMORY.md` (Single Source of Truth)."""
        lines: List[str] = [
            "# Master Brain · Sub-Bot Memory Index",
            "",
            f"_Auto-derived at {_dt.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}. Do not hand-edit._",
            "",
        ]
        for bot_id in sorted(self.cfg.bots.keys()):
            spec = self.cfg.bots[bot_id]
            raw = self.read_bot_memory(bot_id)
            bullets = [
                ln.strip()
                for ln in raw.splitlines()
                if ln.strip().startswith("- ") and "(Record confirmed" not in ln and "(List reusable" not in ln
            ]
            preview = bullets[-5:] if bullets else ["- (No recorded learnings yet)"]
            lines.append(f"## {bot_id} ({spec.name})")
            lines.append(f"- **Dir**: `{spec.project_dir}` | **Harness**: `{spec.harness}`")
            if spec.keywords:
                lines.append(f"- **Keywords**: {', '.join(spec.keywords)}")
            lines.append("- **Recent Memory Highlights**:")
            for b in preview:
                lines.append(f"  {b}")
            lines.append("")

        idx = self.cfg.master_index_path
        idx.parent.mkdir(parents=True, exist_ok=True)
        idx.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
        return idx

    def read_master_index(self) -> str:
        idx = self.cfg.master_index_path
        if not idx.exists():
            self.rebuild_master_index()
        return idx.read_text(encoding="utf-8")

    def read_catalog(self) -> str:
        p = self.cfg.catalog_path
        return p.read_text(encoding="utf-8") if p.exists() else ""

    # ------------------------------------------------------------------
    # SQLite FTS5 Recall Index (BM25 + CJK-safe fallback)
    # ------------------------------------------------------------------
    def _init_fts(self) -> None:
        self.cfg.state_db_path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self.cfg.state_db_path) as conn:
            conn.execute(
                """
                CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts USING fts5(
                    source,
                    bot_id,
                    content
                )
                """
            )

    def reindex_fts(self) -> int:
        """Rebuild the lightweight SQLite FTS5 recall index over all Markdown memory & topic files."""
        docs: List[Tuple[str, str, str]] = []

        def _collect(source: str, bot_id: str, path: Path) -> None:
            if not path.exists():
                return
            text = path.read_text(encoding="utf-8", errors="ignore").strip()
            if not text:
                return
            sections = text.split("\n## ")
            for i, sec in enumerate(sections):
                block = ("## " + sec) if i > 0 else sec
                if block.strip():
                    docs.append((source, bot_id, block.strip()))

        _collect("CATALOG.md", "master", self.cfg.catalog_path)
        _collect("master/MEMORY.md", "master", self.bot_memory_path("master"))
        for tfile in sorted(self.bot_topics_dir("master").glob("*.md")) if self.bot_topics_dir("master").exists() else []:
            _collect(f"master/memory/{tfile.name}", "master", tfile)
        daily_dir = self.cfg.master_dir / "daily"
        if daily_dir.exists():
            for dfile in sorted(daily_dir.glob("*.md")):
                _collect(f"master/daily/{dfile.name}", "master", dfile)

        for bot_id in sorted(self.cfg.bots.keys()):
            _collect(f"bots/{bot_id}/MEMORY.md", bot_id, self.bot_memory_path(bot_id))
            tdir = self.bot_topics_dir(bot_id)
            if tdir.exists():
                for tfile in sorted(tdir.glob("*.md")):
                    _collect(f"bots/{bot_id}/memory/{tfile.name}", bot_id, tfile)

        with sqlite3.connect(self.cfg.state_db_path) as conn:
            conn.execute("DELETE FROM memory_fts")
            conn.executemany("INSERT INTO memory_fts (source, bot_id, content) VALUES (?, ?, ?)", docs)
        return len(docs)

    def search_fts(self, query: str, bot_id: Optional[str] = None, limit: int = 6) -> List[MemoryHit]:
        """Hybrid recall: SQLite FTS5 BM25 first, with CJK substring fallback for Chinese phrases."""
        self.reindex_fts()
        q = query.strip()
        if not q:
            return []

        hits: List[MemoryHit] = []
        seen_keys = set()

        # 1. FTS5 BM25 search (sanitize tokens into safe quoted terms joined by OR)
        tokens = [t for t in re.findall(r"[a-zA-Z0-9_\u4e00-\u9fff]+", q) if len(t) >= 2]
        if tokens:
            fts_expr = " OR ".join(f'"{t}"' for t in tokens[:8])
            with sqlite3.connect(self.cfg.state_db_path) as conn:
                if bot_id:
                    rows = conn.execute(
                        "SELECT source, content, bm25(memory_fts) FROM memory_fts "
                        "WHERE memory_fts MATCH ? AND bot_id = ? ORDER BY bm25(memory_fts) LIMIT ?",
                        (fts_expr, bot_id, limit),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT source, content, bm25(memory_fts) FROM memory_fts "
                        "WHERE memory_fts MATCH ? ORDER BY bm25(memory_fts) LIMIT ?",
                        (fts_expr, limit),
                    ).fetchall()
            for src, content, rank in rows:
                k = (src, content[:80])
                if k not in seen_keys:
                    seen_keys.add(k)
                    hits.append(MemoryHit(source=src, snippet=content[:600], score=float(-rank)))

        # 2. CJK-safe substring fallback (FTS5 unicode61 treats contiguous Chinese as one token)
        if len(hits) < limit:
            with sqlite3.connect(self.cfg.state_db_path) as conn:
                if bot_id:
                    all_rows = conn.execute(
                        "SELECT source, content FROM memory_fts WHERE bot_id = ?", (bot_id,)
                    ).fetchall()
                else:
                    all_rows = conn.execute("SELECT source, content FROM memory_fts").fetchall()
            low_tokens = [t.lower() for t in tokens] or [q.lower()]
            for src, content in all_rows:
                low_c = content.lower()
                matched = sum(1 for t in low_tokens if t in low_c)
                if matched > 0:
                    k = (src, content[:80])
                    if k not in seen_keys:
                        seen_keys.add(k)
                        hits.append(MemoryHit(source=src, snippet=content[:600], score=float(matched)))

        hits.sort(key=lambda h: h.score, reverse=True)
        return hits[:limit]

    def search_all_knowledge(self, query: str, exclude_bot: Optional[str] = None) -> Dict[str, List[str]]:
        """Tier-2 deep search across CATALOG.md, master/MEMORY.md, and all sub-bot memories."""
        hits: Dict[str, List[str]] = {}
        for h in self.search_fts(query, limit=10):
            if exclude_bot and h.source.startswith(f"bots/{exclude_bot}/"):
                continue
            hits.setdefault(h.source, []).append(h.snippet)
        return hits

    def _git_commit_if_repo(self, message: str) -> None:
        if not (self.cfg.root / ".git").exists():
            return
        try:
            subprocess.run(["git", "-C", str(self.cfg.root), "add", "master", "bots"], check=False, capture_output=True)
            subprocess.run(["git", "-C", str(self.cfg.root), "commit", "-m", message], check=False, capture_output=True)
        except Exception:
            pass

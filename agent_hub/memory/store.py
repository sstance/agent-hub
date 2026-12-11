"""Two-tier Markdown memory store.

Architecture:
- Single Source of Truth: Each sub-bot owns and writes ONLY `bots/<id>/MEMORY.md`.
- Master Brain Visibility: Master reads all `bots/*/MEMORY.md` via two tiers:
    Tier 1 (always loaded, ultra-compact): auto-derived `master/INDEX.md` (5-8 lines per bot).
    Tier 2 (on-demand deep dive): direct read of target `bots/<id>/MEMORY.md` when answering `ask-master`.
"""

from __future__ import annotations

import datetime as _dt
import subprocess
from pathlib import Path
from typing import Dict, List, Optional

from agent_hub.config.loader import WorkspaceConfig


class MemoryStore:
    def __init__(self, cfg: WorkspaceConfig) -> None:
        self.cfg = cfg

    def bot_memory_path(self, bot_id: str) -> Path:
        return self.cfg.bots_dir / bot_id / "MEMORY.md"

    def bot_spec_doc_path(self, bot_id: str) -> Path:
        return self.cfg.bots_dir / bot_id / "BOT.md"

    def read_bot_memory(self, bot_id: str) -> str:
        p = self.bot_memory_path(bot_id)
        return p.read_text(encoding="utf-8") if p.exists() else ""

    def append_bot_memory(
        self,
        bot_id: str,
        note: str,
        section: str = "Domain Rules & Pitfalls",
        auto_git_commit: bool = False,
    ) -> Path:
        """Append a dated learning to a specific sub-bot's isolated MEMORY.md and refresh master/INDEX.md."""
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
                # Insert right under section heading
                lines = after.splitlines()
                insert_at = 1 if lines else 0
                lines.insert(insert_at, entry)
                content = parts[0] + header + "\n".join(lines) + ("\n" if not after.endswith("\n") else "")
            else:
                content = content.rstrip() + f"\n\n{header}\n{entry}\n"

        p.write_text(content, encoding="utf-8")
        self.rebuild_master_index()
        if auto_git_commit:
            self._git_commit_if_repo(f"memory({bot_id}): update MEMORY.md and master/INDEX.md")
        return p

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
            preview = bullets[-4:] if bullets else ["- (No recorded learnings yet)"]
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

    def search_all_knowledge(self, query: str, exclude_bot: Optional[str] = None) -> Dict[str, List[str]]:
        """Tier-2 deep search across CATALOG.md and all sub-bot memories for Master Brain."""
        tokens = [t.lower() for t in query.replace("，", " ").replace(",", " ").split() if len(t.strip()) >= 2]
        if not tokens:
            tokens = [query.strip().lower()]

        hits: Dict[str, List[str]] = {}

        def _scan_file(label: str, path: Path) -> None:
            if not path.exists():
                return
            sections = path.read_text(encoding="utf-8").split("\n## ")
            for i, sec in enumerate(sections):
                block = ("## " + sec) if i > 0 else sec
                low = block.lower()
                score = sum(1 for t in tokens if t in low)
                if score > 0:
                    hits.setdefault(label, []).append(block.strip())

        _scan_file("CATALOG.md", self.cfg.catalog_path)
        for bot_id in sorted(self.cfg.bots.keys()):
            if bot_id == exclude_bot:
                continue
            _scan_file(f"bots/{bot_id}/MEMORY.md", self.bot_memory_path(bot_id))

        return hits

    def _git_commit_if_repo(self, message: str) -> None:
        if not (self.cfg.root / ".git").exists():
            return
        try:
            subprocess.run(["git", "-C", str(self.cfg.root), "add", "master/INDEX.md", "bots"], check=False, capture_output=True)
            subprocess.run(["git", "-C", str(self.cfg.root), "commit", "-m", message], check=False, capture_output=True)
        except Exception:
            pass

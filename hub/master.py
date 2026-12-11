"""Master Brain orchestrator: routing, isolated sub-bot execution, and `ask-master` context pruning."""

from __future__ import annotations

import fcntl
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, List, Optional, Tuple

from config.loader import WorkspaceConfig
from core.registry import create_agent
from core.types import AgentRunOptions, AgentRunResult, BotSpec, IncomingEvent, MasterAnswer
from memory.store import MemoryStore


MAX_MASTER_ANSWER_CHARS = 800


class MasterBrain:
    """Hub-and-Spoke coordinator with strict least-privilege context boundaries."""

    def __init__(self, cfg: WorkspaceConfig) -> None:
        self.cfg = cfg
        self.memory = MemoryStore(cfg)

    def route_event(self, event: IncomingEvent) -> Tuple[Optional[BotSpec], float, str]:
        """Route an incoming group/DM message to the right isolated project bot."""
        # 1. Exact group binding (highest priority)
        if event.chat_id:
            for spec in self.cfg.bots.values():
                if event.chat_id in spec.bound_chats:
                    return spec, 1.0, f"bound_chat:{event.chat_id}"

        # 2. Keyword matching across bot specs (works for DMs & multi-project groups)
        haystack = f"{event.text} {event.quoted_text or ''}".lower()
        best_spec: Optional[BotSpec] = None
        best_score = 0
        matched_kw = ""
        for spec in self.cfg.bots.values():
            hits = [kw for kw in spec.keywords if kw.lower() in haystack]
            if len(hits) > best_score:
                best_score = len(hits)
                best_spec = spec
                matched_kw = ",".join(hits)

        if best_spec is not None:
            confidence = min(0.95, 0.65 + 0.15 * best_score)
            return best_spec, confidence, f"keywords:{matched_kw}"

        return None, 0.0, "unmatched"

    def ask_master(self, from_bot: str, query: str, max_chars: int = MAX_MASTER_ANSWER_CHARS) -> MasterAnswer:
        """Pull-on-Demand query from a sub-bot: search global knowledge and return ONLY pruned relevant snippets."""
        hits = self.memory.search_all_knowledge(query, exclude_bot=from_bot)
        sources: List[str] = []
        chunks: List[str] = []

        for src, blocks in hits.items():
            sources.append(src)
            for b in blocks[:2]:
                chunks.append(f"[{src}]\n{b}")

        if not chunks:
            return MasterAnswer(
                from_bot=from_bot,
                query=query,
                answer="未在全局能力目录与其他项目记忆中找到直接匹配项。请先在当前项目内设计最小实现，完成后通过回执上报主脑沉淀。",
                sources=[],
                truncated=False,
            )

        combined = "\n\n".join(chunks)
        truncated = len(combined) > max_chars
        pruned = combined[:max_chars].rstrip() + ("\n...(已按最小上下文原则裁剪)" if truncated else "")
        return MasterAnswer(
            from_bot=from_bot,
            query=query,
            answer=pruned,
            sources=sources,
            truncated=truncated,
        )

    @contextmanager
    def _project_lock(self, bot_id: str) -> Iterator[None]:
        lock_dir = self.cfg.root / ".locks"
        lock_dir.mkdir(parents=True, exist_ok=True)
        lock_file = lock_dir / f"{bot_id}.lock"
        with open(lock_file, "w", encoding="utf-8") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

    def build_bot_prompt(self, spec: BotSpec, task_text: str, history_text: str = "") -> str:
        """Assemble a strictly isolated prompt containing ONLY this bot's own docs, memory & recent turns."""
        bot_doc = self.memory.bot_spec_doc_path(spec.id)
        bot_doc_text = bot_doc.read_text(encoding="utf-8") if bot_doc.exists() else ""
        bot_mem = self.memory.read_bot_memory(spec.id)
        history_block = f"\n--- RECENT CONVERSATION ---\n{history_text}\n" if history_text else ""

        return (
            f"You are the isolated project bot `{spec.id}` ({spec.name}).\n"
            f"Project directory: {spec.project_dir}\n"
            "Rules:\n"
            "1. Only inspect and edit files inside this project directory.\n"
            "2. If you need a cross-project reusable capability or historical fix from another project, "
            f"run: `agent-hub ask-master --workspace \"{self.cfg.root}\" --from {spec.id} --query \"<your question>\"`.\n"
            "3. Reuse existing scripts/logic first; never scaffold a redundant project from scratch.\n\n"
            f"--- BOT PROFILE ---\n{bot_doc_text}\n\n"
            f"--- PROJECT MEMORY (ISOLATED) ---\n{bot_mem}\n"
            f"{history_block}\n"
            f"--- CURRENT TASK ---\n{task_text}\n"
        )

    def run_bot_task(
        self,
        bot_id: str,
        task_text: str,
        ephemeral: bool = False,
        dry_run: bool = False,
        history_text: str = "",
    ) -> AgentRunResult:
        """Execute a task inside a project bot's isolated harness home with per-project concurrency locking."""
        if bot_id not in self.cfg.bots:
            raise KeyError(f"Bot '{bot_id}' is not registered in {self.cfg.root / 'projects.json'}")

        spec = self.cfg.bots[bot_id]
        adapter = create_agent(spec.harness)
        isolated_home = self.cfg.codex_homes_root / "bots" / spec.id
        prompt = self.build_bot_prompt(spec, task_text, history_text=history_text)

        opts = AgentRunOptions(
            cwd=spec.project_dir,
            prompt=prompt,
            isolated_home=isolated_home,
            ephemeral=ephemeral,
            dry_run=dry_run,
        )
        with self._project_lock(spec.id):
            return adapter.run(opts)

    def build_master_prompt(self, user_message: str, history_text: str = "") -> str:
        """Build a context-aware prompt for Master Brain direct conversation with the owner."""
        bots_summary = "\n".join(
            f"- `{b.id}` ({b.name}): dir={b.project_dir}, keywords={b.keywords}, desc={b.description}"
            for b in sorted(self.cfg.bots.values(), key=lambda x: x.id)
        ) or "- (none)"
        master_index = self.memory.read_master_index()[:2500]
        catalog = self.memory.read_catalog()[:2000]
        history_block = f"\n--- 最近对话上下文（务必衔接上文回答） ---\n{history_text}\n" if history_text else ""
        return (
            "你是 agent-hub 的主脑（Master Brain），负责统筹用户本机的所有独立项目 Bot、共享能力目录与日常任务。\n"
            "要求：\n"
            "1. 用自然、简洁、有温度的中文直接回答用户，绝不要机械复读模板。\n"
            "2. 务必结合下方的「最近对话上下文」连续作答，不要丢失上文信息。\n"
            "3. 你了解下方所有已接入的项目 Bot、项目摘要与共享能力目录。\n"
            "4. 回复将直接渲染在飞书 Markdown 卡片中，请保持排版清爽简练。\n\n"
            f"--- 已接入项目 Bot ---\n{bots_summary}\n\n"
            f"--- 全局项目记忆摘要 (master/INDEX.md) ---\n{master_index}\n\n"
            f"--- 共享能力目录 (CATALOG.md) ---\n{catalog}\n"
            f"{history_block}\n"
            f"--- 当前用户消息 ---\n{user_message}\n"
        )

    def run_master_chat(
        self,
        user_message: str,
        dry_run: bool = False,
        history_text: str = "",
    ) -> AgentRunResult:
        """Run a real AI response via the isolated Master Brain harness (zero main-Codex clutter)."""
        adapter = create_agent(self.cfg.default_harness)
        isolated_home = self.cfg.codex_homes_root / "master"
        prompt = self.build_master_prompt(user_message, history_text=history_text)
        opts = AgentRunOptions(
            cwd=self.cfg.root,
            prompt=prompt,
            isolated_home=isolated_home,
            ephemeral=True,
            dry_run=dry_run,
            timeout_sec=180,
        )
        with self._project_lock("master"):
            return adapter.run(opts)

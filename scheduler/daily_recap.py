"""Daily Work Recap Generator & Beautiful Feishu Column-Set Interactive Card.

Aggregates yesterday's (or any target date's) real activity across:
- SQLite `chat_history` (Master Brain & all isolated group bots)
- SQLite `tasks` (group approvals, custom replies, newly onboarded groups)
- SQLite `job_runs` (morning scheduled jobs)
Distills a concise, executive-ready recap via isolated Master Brain, archives it to
`master/daily/YYYY-MM-DD.md` (indexed by FTS5), and renders a clean Feishu Card with
a 4-column KPI header, per-project highlights, and next-day action items.
"""

from __future__ import annotations

import datetime as _dt
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

from config.loader import WorkspaceConfig
from hub.master import MasterBrain


@dataclass
class DailyStats:
    target_date: str
    active_chats: int
    total_turns: int
    tasks_completed: int
    jobs_succeeded: int
    raw_digest: str


def collect_daily_activity(cfg: WorkspaceConfig, target_date: str) -> DailyStats:
    """Collect all activity for `target_date` (YYYY-MM-DD) from SQLite state.db."""
    if not cfg.state_db_path.exists():
        return DailyStats(target_date, 0, 0, 0, 0, "")

    like_prefix = f"{target_date}%"
    chat_names: Dict[str, str] = {}
    if cfg.feishu.owner_chat_id:
        chat_names[cfg.feishu.owner_chat_id] = "主脑私聊"
    for b in cfg.bots.values():
        for cid in b.bound_chats:
            chat_names[cid] = f"{b.name} ({b.id})"

    with sqlite3.connect(cfg.state_db_path) as conn:
        conn.row_factory = sqlite3.Row
        turns = conn.execute(
            "SELECT chat_id, role, content, created_at FROM chat_history WHERE created_at LIKE ? ORDER BY seq ASC",
            (like_prefix,),
        ).fetchall()
        tasks = conn.execute(
            "SELECT task_id, bot_id, status, raw_text, updated_at FROM tasks WHERE updated_at LIKE ? ORDER BY seq ASC",
            (like_prefix,),
        ).fetchall()
        try:
            jobs = conn.execute(
                "SELECT bot_id, job_id, status, summary FROM job_runs WHERE biz_date = ?",
                (target_date,),
            ).fetchall()
        except sqlite3.OperationalError:
            jobs = []

    by_chat: Dict[str, List[str]] = {}
    for t in turns:
        label = chat_names.get(t["chat_id"], t["chat_id"])
        role = "用户" if t["role"] == "user" else "AI"
        snippet = str(t["content"]).replace("\n", " ")[:180]
        by_chat.setdefault(label, []).append(f"[{t['created_at'][11:16]}] {role}: {snippet}")

    sections: List[str] = []
    if by_chat:
        sections.append("## 对话与协作记录")
        for label, lines in by_chat.items():
            sections.append(f"### {label} ({len(lines)} 条)")
            sections.extend(f"- {ln}" for ln in lines[:12])
    if tasks:
        sections.append("## 审批与入驻任务")
        for tk in tasks:
            sections.append(f"- #{tk['task_id']} [{tk['status']}] {tk['bot_id']}: {str(tk['raw_text'])[:100]}")
    if jobs:
        sections.append("## 定时任务执行")
        for j in jobs:
            sections.append(f"- {j['bot_id']}/{j['job_id']} [{j['status']}]: {j['summary']}")

    return DailyStats(
        target_date=target_date,
        active_chats=len(by_chat),
        total_turns=len(turns),
        tasks_completed=sum(1 for tk in tasks if tk["status"] == "delivered"),
        jobs_succeeded=sum(1 for j in jobs if j["status"] == "succeeded"),
        raw_digest="\n".join(sections),
    )


def build_daily_recap_card(
    stats: DailyStats,
    summary_markdown: str,
    archive_rel_path: str,
) -> Dict[str, Any]:
    """Render a sleek Feishu Interactive Card with a 4-column KPI bar + clean Markdown sections."""

    def _kpi_col(label: str, value: str, color: str = "blue") -> Dict[str, Any]:
        return {
            "tag": "column",
            "width": "weighted",
            "weight": 1,
            "vertical_align": "top",
            "elements": [
                {
                    "tag": "markdown",
                    "content": f"<font color='grey'>{label}</font>\n**<font color='{color}'>{value}</font>**",
                }
            ],
        }

    return {
        "config": {"wide_screen_mode": True},
        "header": {
            "title": {"tag": "plain_text", "content": f"☀️ 昨日工作复盘 · {stats.target_date}"},
            "template": "indigo",
        },
        "elements": [
            {
                "tag": "column_set",
                "flex_mode": "bisect",
                "background_style": "grey",
                "columns": [
                    _kpi_col("活跃群/会话", str(stats.active_chats), "blue"),
                    _kpi_col("交互轮次", str(stats.total_turns), "blue"),
                    _kpi_col("完成审批", str(stats.tasks_completed), "green"),
                    _kpi_col("定时成功", str(stats.jobs_succeeded), "green"),
                ],
            },
            {"tag": "hr"},
            {"tag": "markdown", "content": summary_markdown},
            {"tag": "hr"},
            {
                "tag": "note",
                "elements": [
                    {
                        "tag": "plain_text",
                        "content": f"📁 永久归档：{archive_rel_path} · 已入主脑 FTS5 检索",
                    }
                ],
            },
        ],
    }


def generate_daily_recap(
    cfg: WorkspaceConfig,
    target_date: Optional[str] = None,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """Generate daily recap Markdown archive + Feishu card JSON for `target_date` (defaults to yesterday)."""
    date_str = target_date or (_dt.date.today() - _dt.timedelta(days=1)).isoformat()
    stats = collect_daily_activity(cfg, date_str)
    brain = MasterBrain(cfg)

    if not stats.raw_digest:
        summary_md = f"**{date_str}** 暂无记录在案的群聊协作或审批任务。"
    elif dry_run:
        summary_md = f"**已完成汇总（dry-run）**\n- 活跃会话：{stats.active_chats} 个\n- 对话轮次：{stats.total_turns} 条"
    else:
        prompt = (
            f"你是 agent-hub 主脑，请根据下方 {date_str} 的真实工作记录，写一份**极简、清晰、适合飞书卡片阅读的复盘**（中文，不超过 350 字）。\n"
            "严格按以下两段输出（不要输出多余寒暄）：\n"
            "**核心产出**\n"
            "- 用 `✅` / `🔧` 开头，按项目/群合并提炼 3~6 条最关键的进展与交付。\n\n"
            "**今日待跟进**\n"
            "- 用 `⏳` 开头，列出 1~3 条昨天提到的待办或需确认项（若无则写“暂无明确遗留待办”）。\n\n"
            f"--- {date_str} 原始记录 ---\n{stats.raw_digest[:4500]}\n"
        )
        res = brain.run_master_chat(prompt, dry_run=False)
        summary_md = (res.stdout or "").strip() if res.ok else stats.raw_digest[:1200]

    # Archive to master/daily/YYYY-MM-DD.md
    daily_dir = cfg.master_dir / "daily"
    daily_dir.mkdir(parents=True, exist_ok=True)
    archive_path = daily_dir / f"{date_str}.md"
    archive_text = (
        f"# 每日工作复盘 · {date_str}\n\n"
        f"- 活跃会话：{stats.active_chats} | 交互轮次：{stats.total_turns} | "
        f"完成审批：{stats.tasks_completed} | 定时成功：{stats.jobs_succeeded}\n\n"
        f"{summary_md}\n"
    )
    archive_path.write_text(archive_text, encoding="utf-8")
    brain.memory.reindex_fts()

    rel_path = f"master/daily/{date_str}.md"
    card = build_daily_recap_card(stats, summary_md, rel_path)
    return {
        "date": date_str,
        "stats": stats.__dict__,
        "summary": summary_md,
        "archive_path": str(archive_path),
        "card": card,
    }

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
import json
import shutil
import sqlite3
import subprocess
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


def create_feishu_recap_doc(
    title: str,
    markdown_body: str,
    identity: str = "user",
    dry_run: bool = False,
) -> Optional[str]:
    """Create a nicely formatted Feishu Cloud Document via `lark-cli docs +create` and return its URL."""
    if dry_run:
        return "https://feishu.cn/docx/dry_run_preview"
    lark_bin = shutil.which("lark-cli") or "lark-cli"
    cmd = [
        lark_bin,
        "docs",
        "+create",
        "--as",
        identity,
        "--title",
        title,
        "--doc-format",
        "markdown",
        "--content",
        "-",
    ]
    proc = subprocess.run(cmd, input=markdown_body, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"lark-cli docs +create failed ({proc.returncode}): {proc.stderr.strip()}")
    try:
        payload = json.loads(proc.stdout or "{}")
        data = payload.get("data") or payload
        url = data.get("url") or data.get("doc_url") or data.get("document_url")
        if url:
            return str(url)
        doc_id = data.get("document_id") or data.get("doc_id") or (data.get("document") or {}).get("document_id")
        if doc_id:
            return f"https://feishu.cn/docx/{doc_id}"
    except json.JSONDecodeError:
        pass
    return None


def build_daily_recap_card(
    stats: DailyStats,
    summary_markdown: str,
    archive_rel_path: str,
    doc_url: Optional[str] = None,
) -> Dict[str, Any]:
    """Render a sleek Feishu Interactive Card with a 4-column KPI bar + link button to the Feishu Cloud Doc."""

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

    elements: List[Dict[str, Any]] = [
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
    ]

    if doc_url:
        elements.append(
            {
                "tag": "action",
                "actions": [
                    {
                        "tag": "button",
                        "text": {"tag": "plain_text", "content": "📄 打开完整飞书复盘文档"},
                        "type": "primary",
                        "url": doc_url,
                    }
                ],
            }
        )

    elements.extend(
        [
            {"tag": "hr"},
            {
                "tag": "note",
                "elements": [
                    {
                        "tag": "plain_text",
                        "content": f"📁 本地归档：{archive_rel_path} · 已入主脑 FTS5 检索",
                    }
                ],
            },
        ]
    )

    return {
        "config": {"wide_screen_mode": True},
        "header": {
            "title": {"tag": "plain_text", "content": f"☀️ 工作复盘 · {stats.target_date}"},
            "template": "indigo",
        },
        "elements": elements,
    }


def generate_daily_recap(
    cfg: WorkspaceConfig,
    target_date: Optional[str] = None,
    create_doc: bool = True,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """Generate a polished Feishu Cloud Doc + local Markdown archive + Feishu notification card."""
    date_str = target_date or (_dt.date.today() - _dt.timedelta(days=1)).isoformat()
    stats = collect_daily_activity(cfg, date_str)
    brain = MasterBrain(cfg)

    kpi_table = (
        f"| 复盘日期 | 活跃群/会话 | AI 协作轮次 | 完成审批/入驻 | 定时任务成功 |\n"
        f"| :---: | :---: | :---: | :---: | :---: |\n"
        f"| **{date_str}** | **{stats.active_chats}** | **{stats.total_turns}** | "
        f"**{stats.tasks_completed}** | **{stats.jobs_succeeded}** |"
    )

    if not stats.raw_digest:
        doc_body_md = (
            f"> ☀️ **{date_str} 工作复盘**：当日暂无记录在案的群聊协作或审批任务。\n\n"
            f"## 一、数据总览\n\n{kpi_table}\n"
        )
        card_summary_md = f"**{date_str}** 暂无记录在案的群聊协作或审批任务。"
    elif dry_run:
        doc_body_md = (
            f"> ☀️ **{date_str} 工作复盘（dry-run）**\n\n"
            f"## 一、数据总览\n\n{kpi_table}\n\n"
            f"## 二、协作明细\n\n- 活跃会话：{stats.active_chats} 个\n- 对话轮次：{stats.total_turns} 条\n"
        )
        card_summary_md = f"**已完成汇总（dry-run）**\n- 活跃会话：{stats.active_chats} 个\n- 对话轮次：{stats.total_turns} 条"
    else:
        prompt = (
            f"你是 agent-hub 主脑，请根据下方 {date_str} 的真实工作记录，撰写一份**结构美观、重点突出、清晰明了的中文飞书云文档复盘正文**。\n"
            "严格按以下 Markdown 结构输出（不要输出一级标题和开场白，直接从引用块开始）：\n\n"
            "> 💡 **一句话总览**：用一句话高度概括今天最重要的成果。\n\n"
            "## 二、核心产出与项目进展\n"
            "| 所属项目/群 | 核心事项与产出 | 当前状态 |\n"
            "| :--- | :--- | :---: |\n"
            "（按项目/群合并提炼 4~7 行，状态用 `✅ 已完成` / `🔧 推进中` / `⏳ 待跟进`）\n\n"
            "## 三、关键细节与已沉淀经验\n"
            "- 用简洁要点列出 3~5 条值得留档的决策、规则变更或排查结论。\n\n"
            "## 四、明日待跟进清单\n"
            "- [ ] 列出 2~4 条明天需要继续盯进的具体事项（可直接勾选）。\n\n"
            f"--- {date_str} 原始记录 ---\n{stats.raw_digest[:5500]}\n"
        )
        res = brain.run_master_chat(prompt, dry_run=False)
        ai_section = (res.stdout or "").strip() if res.ok else stats.raw_digest[:2000]
        doc_body_md = f"## 一、数据总览\n\n{kpi_table}\n\n{ai_section}\n"

        # Compact 3-bullet executive preview for the Feishu card
        preview_lines = [
            ln.strip()
            for ln in ai_section.splitlines()
            if ln.strip().startswith(">") or ln.strip().startswith("- [ ]") or ln.strip().startswith("- ")
        ]
        card_summary_md = "\n".join(preview_lines[:6]) or f"**{date_str}** 复盘文档已生成，点击下方按钮查看完整排版。"

    # 1. Local permanent Markdown archive (indexed into FTS5)
    daily_dir = cfg.master_dir / "daily"
    daily_dir.mkdir(parents=True, exist_ok=True)
    archive_path = daily_dir / f"{date_str}.md"
    archive_path.write_text(f"# 工作复盘 · {date_str}\n\n{doc_body_md}", encoding="utf-8")
    brain.memory.reindex_fts()

    # 2. Create real Feishu Cloud Document
    doc_url: Optional[str] = None
    if create_doc:
        doc_url = create_feishu_recap_doc(
            title=f"工作复盘 · {date_str}",
            markdown_body=doc_body_md,
            identity=cfg.feishu.identity,
            dry_run=dry_run,
        )

    rel_path = f"master/daily/{date_str}.md"
    card = build_daily_recap_card(stats, card_summary_md, rel_path, doc_url=doc_url)
    return {
        "date": date_str,
        "stats": stats.__dict__,
        "summary": card_summary_md,
        "doc_url": doc_url,
        "archive_path": str(archive_path),
        "card": card,
    }

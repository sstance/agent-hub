"""Daily Work Recap Generator — Native Feishu DocxXML Dashboard + Sleek Notification Card.

Produces a scannable, 1-screen visual Feishu Cloud Document using native DocxXML:
- 4-column colored KPI metric cards (`<grid>` + `<callout>`)
- 1-sentence purple executive highlight banner
- 2-column side-by-side dashboard: Left = "✅ 昨日完成" (light-green), Right = "🔥 今日必盯" (light-orange `<checkbox>`)
- Compact project progress table with colored status cells (zero walls of text)
"""

from __future__ import annotations

import datetime as _dt
import html as _html
import json
import re
import shutil
import sqlite3
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

from config.loader import WorkspaceConfig
from hub.master import MasterBrain
from memory.codex_sync import list_codex_sessions_for_date, sync_codex_sessions


@dataclass
class DailyStats:
    target_date: str
    active_chats: int
    total_turns: int
    tasks_completed: int
    jobs_succeeded: int
    raw_digest: str


def _esc(text: str) -> str:
    return _html.escape(str(text or "").strip(), quote=False).replace("\n", "<br/>")


def collect_daily_activity(cfg: WorkspaceConfig, target_date: str) -> DailyStats:
    """Collect all activity for `target_date` (YYYY-MM-DD) from SQLite state.db + direct Codex sessions."""
    sync_codex_sessions(cfg)
    if not cfg.state_db_path.exists():
        return DailyStats(target_date, 0, 0, 0, 0, "")

    like_prefix = f"{target_date}%"
    chat_names: Dict[str, str] = {}
    if cfg.feishu.owner_chat_id:
        chat_names[cfg.feishu.owner_chat_id] = "主脑私聊"
    for b in cfg.bots.values():
        for cid in b.bound_chats:
            chat_names[cid] = f"{b.name} ({b.id})"

    known_chat_names: Dict[str, str] = {}
    with sqlite3.connect(cfg.state_db_path) as conn:
        conn.row_factory = sqlite3.Row
        try:
            for row in conn.execute("SELECT chat_id, name FROM known_bot_chats").fetchall():
                if row["chat_id"] and row["name"]:
                    known_chat_names[str(row["chat_id"])] = str(row["name"])
        except sqlite3.OperationalError:
            pass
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

    for b in cfg.bots.values():
        for cid in b.bound_chats:
            grp = known_chat_names.get(cid) or b.name
            chat_names[cid] = f"项目:{b.name} | 群名称:{grp}"
    if cfg.feishu.owner_chat_id:
        chat_names[cfg.feishu.owner_chat_id] = "项目:主脑私聊 | 群名称:开发应用私聊"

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

    codex_direct = list_codex_sessions_for_date(cfg, target_date)
    if codex_direct:
        sections.append("## 主 Codex 直接协作记录（未 @开发应用，已自动增量同步）")
        for item in codex_direct[:20]:
            b_label = cfg.bots[item["bot_id"]].name if item["bot_id"] in cfg.bots else "主脑/未归类"
            sections.append(f"- [{item['time']}] 项目:{b_label} | 群名称:主Codex直连 :: {item['thread_name']}")

    return DailyStats(
        target_date=target_date,
        active_chats=len(by_chat),
        total_turns=len(turns),
        tasks_completed=sum(1 for tk in tasks if tk["status"] == "delivered"),
        jobs_succeeded=sum(1 for j in jobs if j["status"] == "succeeded"),
        raw_digest="\n".join(sections),
    )


def _build_group_name_map(cfg: WorkspaceConfig) -> Dict[str, str]:
    """Map bot/project names & IDs to plain Feishu group names (no hyperlinks)."""
    known_chat_names: Dict[str, str] = {}
    if cfg.state_db_path.exists():
        try:
            with sqlite3.connect(cfg.state_db_path) as conn:
                conn.row_factory = sqlite3.Row
                for row in conn.execute("SELECT chat_id, name FROM known_bot_chats").fetchall():
                    if row["chat_id"] and row["name"]:
                        known_chat_names[str(row["chat_id"])] = str(row["name"])
        except sqlite3.OperationalError:
            pass

    groups: Dict[str, str] = {
        "主脑私聊": "开发应用私聊",
        "master": "开发应用私聊",
    }
    for b in cfg.bots.values():
        grp = b.name
        if b.bound_chats and b.bound_chats[0] in known_chat_names:
            grp = known_chat_names[b.bound_chats[0]]
        groups[b.name] = grp
        groups[b.id] = grp
        groups[f"{b.name} ({b.id})"] = grp
    return groups


def _resolve_group_name(proj_label: str, group_map: Dict[str, str]) -> str:
    if proj_label in group_map:
        return group_map[proj_label]
    low = proj_label.lower()
    for k, grp in group_map.items():
        if k.lower() in low or low in k.lower():
            return grp
    return "-"


def build_recap_docx_xml(
    stats: DailyStats,
    structured: Dict[str, Any],
    group_names: Optional[Dict[str, str]] = None,
) -> str:
    """Build a visual, 1-screen native Feishu DocxXML dashboard (cards + 2-column done/todo + 4-col table)."""
    headline = _esc(structured.get("headline") or f"{stats.target_date} 工作进展已归档。")
    done_items: List[str] = [str(x).strip() for x in (structured.get("done") or []) if str(x).strip()][:5]
    todo_items: List[str] = [str(x).strip() for x in (structured.get("todo") or []) if str(x).strip()][:5]
    rows: List[Dict[str, str]] = [r for r in (structured.get("projects") or []) if isinstance(r, dict)][:7]

    done_xml = (
        "<ul>" + "".join(f"<li>{_esc(item)}</li>" for item in done_items) + "</ul>"
        if done_items
        else "<p><span text-color=\"gray\">暂无已完成项</span></p>"
    )
    todo_xml = (
        "".join(f'<checkbox done="false">{_esc(item)}</checkbox>' for item in todo_items)
        if todo_items
        else '<p><span text-color="gray">暂无待跟进项</span></p>'
    )

    table_rows_xml = []
    gmap = group_names or {}
    for r in rows:
        raw_proj = str(r.get("project", "")).strip()
        raw_grp = str(r.get("group", "")).strip() or _resolve_group_name(raw_proj, gmap)
        proj = _esc(raw_proj)
        grp = _esc(raw_grp)
        summary = _esc(r.get("summary", ""))
        status = str(r.get("status", "推进中")).strip()
        if "完成" in status or "done" in status.lower():
            bg = "light-green"
            badge = f"✅ {_esc(status.replace('✅', '').strip() or '已完成')}"
        elif "待" in status or "风险" in status:
            bg = "light-red"
            badge = f"⏳ {_esc(status.replace('⏳', '').strip() or '待跟进')}"
        else:
            bg = "light-orange"
            badge = f"🔧 {_esc(status.replace('🔧', '').strip() or '推进中')}"
        table_rows_xml.append(
            f"<tr>"
            f"<td><p><b>{proj}</b></p></td>"
            f"<td><p>{grp}</p></td>"
            f"<td><p>{summary}</p></td>"
            f'<td background-color="{bg}" vertical-align="middle"><p align="center">{badge}</p></td>'
            f"</tr>"
        )

    table_block = ""
    if table_rows_xml:
        table_block = (
            "<h2>📌 项目速览</h2>"
            "<table>"
            '<colgroup><col width="150" /><col width="180" /><col width="380" /><col width="110" /></colgroup>'
            "<thead><tr>"
            '<th background-color="light-gray"><p><b>项目</b></p></th>'
            '<th background-color="light-gray"><p><b>群名称</b></p></th>'
            '<th background-color="light-gray"><p><b>一句话进展</b></p></th>'
            '<th background-color="light-gray"><p align="center"><b>状态</b></p></th>'
            "</tr></thead>"
            f"<tbody>{''.join(table_rows_xml)}</tbody>"
            "</table>"
        )

    return (
        f'<callout emoji="✨" background-color="light-purple" border-color="purple">'
        f"<p><b>核心结论</b>：{headline}</p>"
        f"</callout>"
        f"<grid>"
        f'<column width-ratio="0.25"><callout emoji="💬" background-color="light-blue" border-color="blue">'
        f'<p align="center"><b>{stats.active_chats}</b></p><p align="center"><span text-color="gray">活跃群/会话</span></p>'
        f"</callout></column>"
        f'<column width-ratio="0.25"><callout emoji="⚡" background-color="light-purple" border-color="purple">'
        f'<p align="center"><b>{stats.total_turns}</b></p><p align="center"><span text-color="gray">AI 协作轮次</span></p>'
        f"</callout></column>"
        f'<column width-ratio="0.25"><callout emoji="✅" background-color="light-green" border-color="green">'
        f'<p align="center"><b>{stats.tasks_completed}</b></p><p align="center"><span text-color="gray">完成审批/入驻</span></p>'
        f"</callout></column>"
        f'<column width-ratio="0.25"><callout emoji="⏰" background-color="light-orange" border-color="orange">'
        f'<p align="center"><b>{stats.jobs_succeeded}</b></p><p align="center"><span text-color="gray">定时成功</span></p>'
        f"</callout></column>"
        f"</grid>"
        f"<grid>"
        f'<column width-ratio="0.5"><callout emoji="✅" background-color="light-green" border-color="green">'
        f"<p><b>昨日已完成</b></p>{done_xml}"
        f"</callout></column>"
        f'<column width-ratio="0.5"><callout emoji="🔥" background-color="light-orange" border-color="orange">'
        f"<p><b>今日必盯（可勾选）</b></p>{todo_xml}"
        f"</callout></column>"
        f"</grid>"
        f"{table_block}"
        f"<hr/>"
        f'<p><span text-color="gray">由 agent-hub 主脑自动生成 · 本地归档 master/daily/{_esc(stats.target_date)}.md</span></p>'
    )


def create_feishu_recap_doc(
    title: str,
    xml_body: str,
    identity: str = "user",
    dry_run: bool = False,
) -> Optional[str]:
    """Create a rich native DocxXML Feishu Cloud Document via `lark-cli docs +create`."""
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
        "xml",
        "--content",
        "-",
    ]
    proc = subprocess.run(cmd, input=xml_body, capture_output=True, text=True, check=False)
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
    """Render a sleek Feishu Interactive Card with a 4-column KPI bar + open-doc button."""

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
                _kpi_col("协作轮次", str(stats.total_turns), "blue"),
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
                        "text": {"tag": "plain_text", "content": "📄 打开完整飞书复盘看板"},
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
            "title": {"tag": "plain_text", "content": f"☀️ 工作复盘看板 · {stats.target_date}"},
            "template": "indigo",
        },
        "elements": elements,
    }


def _extract_structured_recap(brain: MasterBrain, stats: DailyStats, dry_run: bool) -> Dict[str, Any]:
    if not stats.raw_digest or dry_run:
        return {
            "headline": f"{stats.target_date} 活跃 {stats.active_chats} 个会话，完成 {stats.tasks_completed} 项审批。",
            "done": [f"完成 {stats.total_turns} 轮 AI 协作"] if stats.total_turns else [],
            "todo": [],
            "projects": [],
        }

    prompt = (
        f"你是 agent-hub 主脑，请把 {stats.target_date} 的工作记录浓缩成**极简看板 JSON**（少字、精炼、一目了然，绝不写长句）。\n"
        "严格只输出合法 JSON（不要 Markdown 代码块外的废话）：\n"
        "{\n"
        '  "headline": "不超过28字的一句话核心结论",\n'
        '  "done": ["每条不超过18字，最多4条昨日完成项"],\n'
        '  "todo": ["每条不超过20字，最多4条今日必盯待办"],\n'
        '  "projects": [\n'
        '    {"project": "项目名(<=10字)", "group": "对应飞书群名称(原文照抄)", "summary": "一句话进展(<=24字)", "status": "已完成|推进中|待跟进"}\n'
        "  ]\n"
        "}\n\n"
        f"--- {stats.target_date} 原始记录 ---\n{stats.raw_digest[:5000]}\n"
    )
    res = brain.run_master_chat(prompt, dry_run=False)
    if res.ok and res.stdout:
        m = re.search(r"\{.*\}", res.stdout, re.S)
        if m:
            try:
                parsed = json.loads(m.group(0))
                if isinstance(parsed, dict):
                    return parsed
            except json.JSONDecodeError:
                pass
    return {
        "headline": f"{stats.target_date} 工作记录已自动汇总。",
        "done": [f"处理 {stats.total_turns} 轮对话协作"],
        "todo": [],
        "projects": [],
    }


def generate_daily_recap(
    cfg: WorkspaceConfig,
    target_date: Optional[str] = None,
    create_doc: bool = True,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """Generate a native DocxXML visual Feishu Cloud Doc + local Markdown archive + Feishu card."""
    date_str = target_date or (_dt.date.today() - _dt.timedelta(days=1)).isoformat()
    stats = collect_daily_activity(cfg, date_str)
    brain = MasterBrain(cfg)

    structured = _extract_structured_recap(brain, stats, dry_run=dry_run)
    group_names = _build_group_name_map(cfg)
    xml_body = build_recap_docx_xml(stats, structured, group_names=group_names)

    # Compact card preview (ultra-short, 4 lines max)
    card_lines = [f"✨ **{structured.get('headline', '')}**"]
    if structured.get("todo"):
        card_lines.append("**🔥 今日必盯：**")
        for item in structured["todo"][:3]:
            card_lines.append(f"- {item}")
    card_summary_md = "\n".join(card_lines)

    # Local permanent Markdown archive (indexed into FTS5)
    daily_dir = cfg.master_dir / "daily"
    daily_dir.mkdir(parents=True, exist_ok=True)
    archive_path = daily_dir / f"{date_str}.md"
    md_lines = [
        f"# 工作复盘 · {date_str}",
        "",
        f"> {structured.get('headline', '')}",
        "",
        "## 昨日已完成",
        *[f"- ✅ {x}" for x in (structured.get("done") or [])],
        "",
        "## 今日必盯",
        *[f"- [ ] {x}" for x in (structured.get("todo") or [])],
        "",
        "## 项目速览",
        *[
            f"- **{r.get('project')}**（{r.get('group') or '-'}）[{r.get('status')}]: {r.get('summary')}"
            for r in (structured.get("projects") or [])
        ],
    ]
    archive_path.write_text("\n".join(md_lines).strip() + "\n", encoding="utf-8")
    brain.memory.reindex_fts()

    doc_url: Optional[str] = None
    if create_doc:
        doc_url = create_feishu_recap_doc(
            title=f"☀️ 工作复盘看板 · {date_str}",
            xml_body=xml_body,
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

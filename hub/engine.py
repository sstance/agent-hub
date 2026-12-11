"""End-to-end Hub Engine: noise filtering, mobile owner approval loop, isolated execution, and delivery."""

from __future__ import annotations

import re
from typing import Optional

from config.loader import WorkspaceConfig
from core.types import IncomingEvent, PlatformAdapter
from hub.master import MasterBrain
from hub.state import HubStateStore, TaskRecord


# Short acknowledgments / small talk that should never wake a coding agent
_NOISE_PATTERNS = {
    "ok",
    "okay",
    "好的",
    "好",
    "收到",
    "嗯",
    "嗯嗯",
    "谢谢",
    "多谢",
    "辛苦了",
    "知道了",
    "明白",
    "666",
    "1",
    "+1",
}


_GREETING_PATTERNS = {
    "help",
    "帮助",
    "菜单",
}


def is_greeting_message(text: str) -> bool:
    cleaned = re.sub(r"@\S+", "", text).strip().lower()
    cleaned = re.sub(r"[\s!！。.,，~～?？]+$", "", cleaned)
    return cleaned in _GREETING_PATTERNS


def is_noise_message(text: str) -> bool:
    cleaned = re.sub(r"@\S+", "", text).strip().lower()
    cleaned = re.sub(r"[\s!！。.,，~～?？]+$", "", cleaned)
    if not cleaned:
        return True
    if cleaned in _NOISE_PATTERNS:
        return True
    if len(cleaned) <= 1:
        return True
    return False


class HubEngine:
    """Coordinates incoming IM events, owner approval gate, isolated sub-bot runs, and delivery."""

    def __init__(
        self,
        cfg: WorkspaceConfig,
        platform: PlatformAdapter,
        dry_run: bool = False,
        auto_diagnose_group: bool = False,
    ) -> None:
        self.cfg = cfg
        self.platform = platform
        self.dry_run = dry_run
        self.auto_diagnose_group = auto_diagnose_group
        self.brain = MasterBrain(cfg)
        self.state = HubStateStore(cfg.state_db_path)

    def handle_event(self, event: IncomingEvent) -> Optional[str]:
        """Process one normalized incoming event. Returns a summary string if acted upon, else None."""
        if self.state.is_processed(event.message_id):
            return None
        self.state.mark_processed(event.message_id, event.chat_id)

        # 1. Owner control chat (Master Brain direct P2P / CLI): direct conversation, no #T001 friction
        if self._is_owner_control_chat(event):
            cmd_reply = self._try_handle_owner_command(event.text, chat_id=event.chat_id)
            if cmd_reply is not None:
                self.platform.send_to_owner("主脑回执", cmd_reply)
                return cmd_reply

            if is_greeting_message(event.text):
                bots_lines = "\n".join(
                    f"- **`{b.id}`**（{b.name}）" for b in sorted(self.cfg.bots.values(), key=lambda x: x.id)
                ) or "- （暂未注册项目 Bot）"
                welcome = (
                    "主脑在线，随时待命（实时模式 · 主 Codex 零污染）。\n\n"
                    f"**当前已接入的项目 Bot：**\n{bots_lines}\n\n"
                    "**你可以直接：**\n"
                    "- 直接说需求（带项目关键词会自动路由到对应隔离 Bot 执行并回报）\n"
                    "- 发 `状态` 查看任务台账\n"
                    "- 群里同事 `@你` 的需求会先发确认卡到这里，由你拍板后再执行/回群"
                )
                self.platform.send_to_owner("agent-hub · 主脑在线", welcome)
                return welcome

            if is_noise_message(event.text):
                return None

            return self._handle_owner_direct_request(event)

        # 1b. Open bot group: ANY group member mentioning @bot can operate it directly in-group
        if event.chat_type == "open_group" or event.chat_id in self.cfg.feishu.open_chats:
            return self._handle_open_group_request(event)

        # 2. Drop trivial acknowledgments / noise in external chats
        if is_noise_message(event.text):
            return None

        # 3. Route to an isolated project bot
        spec, confidence, reason = self.brain.route_event(event)
        bot_id = spec.id if spec else "unassigned"
        thread_id = event.thread_id or event.message_id

        rec = self.state.create_task(
            platform=event.platform,
            source_chat_id=event.chat_id,
            source_message_id=event.message_id,
            thread_id=thread_id,
            sender_name=event.sender_name,
            raw_text=event.text,
            bot_id=bot_id,
            confidence=confidence,
            status="pending_confirm",
        )

        # 4. If auto_diagnose_group is enabled and a project bot matched: run read-only diagnosis immediately,
        #    so the owner only confirms ONCE before sending back to the group.
        if self.auto_diagnose_group and spec is not None:
            status_mid = self._send_status_card(
                f"⏳ 群需求自动排查中 #{rec.task_id} · {spec.id}",
                f"来源：`{event.chat_id}` · {event.sender_name}\n内容：{event.text}\n\n正在隔离环境中做只读排查并拟定回群草稿，请稍候…",
            )
            self.state.update_task(rec.task_id, status="running")
            diag_prompt = (
                f"业务群（{event.chat_id}）成员 {event.sender_name} @了负责人，内容如下：\n{event.text}\n\n"
                "请你仅做【只读排查与分析】（不要直接修改生产代码、不要写线上表）：\n"
                "1. 简明给出根因定位或当前状态；\n"
                "2. 若需改代码，给出具体修改建议；\n"
                "3. 最后附一段简短得体的【拟回群草稿】，供负责人确认后发回原群。"
            )
            res = self.brain.run_bot_task(spec.id, diag_prompt, ephemeral=True, dry_run=self.dry_run)
            if res.ok:
                draft = (res.stdout or "(无文本输出)").strip()
                self.state.update_task(rec.task_id, status="awaiting_delivery", draft_reply=draft)
                card_body = (
                    f"**任务编号**：`#{rec.task_id}` · 命中 **`{spec.id}`**（{spec.name}）\n"
                    f"**来源**：`{event.chat_id}` · {event.sender_name}\n"
                    f"**原消息**：{event.text}\n\n"
                    f"--- 排查结果与回群草稿 ---\n{draft[:2200]}\n\n"
                    f"**发群前确认（不会自动发群）：**\n"
                    f"- 回 `确认 #{rec.task_id}` → 按上述内容发回原群\n"
                    f"- 回 `回复 #{rec.task_id} <你改好的话>` → 用自定义文案以你身份发回原群\n"
                    f"- 回 `取消 #{rec.task_id}` → 不发群，仅本地留存"
                )
                self._send_or_update_owner(status_mid, f"待确认发群 #{rec.task_id} · {spec.id}", card_body, template="green")
                return card_body
            err = (res.stderr or res.stdout or f"exit={res.exit_code}").strip()
            self.state.update_task(rec.task_id, status="failed", draft_reply=err)
            fail_body = f"自动排查失败：\n```\n{err[:1000]}\n```\n可回 `确认 #{rec.task_id}` 重试或 `取消 #{rec.task_id}`。"
            self._send_or_update_owner(status_mid, f"❌ 排查失败 #{rec.task_id}", fail_body, template="red")
            return fail_body

        # 5. Manual 2-step Human-in-the-Loop mobile approval prompt to owner (never auto-reply in group)
        candidates = ", ".join(sorted(self.cfg.bots.keys())) or "(无)"
        if spec:
            card_body = (
                f"任务编号：**#{rec.task_id}**\n"
                f"来源：`{event.chat_id}` · {event.sender_name}\n"
                f"内容：{event.text}\n"
                f"命中项目 Bot：**{spec.id}** ({spec.name}) · 置信度 {int(confidence * 100)}% ({reason})\n\n"
                f"手机回复：\n"
                f"- `确认 #{rec.task_id}` → 派给 {spec.id}（隔离环境执行）\n"
                f"- `切换 #{rec.task_id} <bot_id>` → 改派其他项目（可选：{candidates}）\n"
                f"- `取消 #{rec.task_id}` → 忽略此条"
            )
        else:
            card_body = (
                f"任务编号：**#{rec.task_id}**（未自动匹配到已有项目）\n"
                f"来源：`{event.chat_id}` · {event.sender_name}\n"
                f"内容：{event.text}\n\n"
                f"手机回复：\n"
                f"- `切换 #{rec.task_id} <bot_id>` → 指定项目（可选：{candidates}）\n"
                f"- `取消 #{rec.task_id}` → 忽略此条"
            )

        self.platform.send_to_owner(f"新任务待确认 #{rec.task_id}", card_body)
        return card_body

    def approve_task(self, task_id: str) -> str:
        """Advance a task through its 2-step mobile gate: pending_confirm -> execute; awaiting_delivery -> send."""
        rec = self.state.get_task(task_id)
        if not rec:
            return f"未找到任务 #{task_id}"

        if rec.status == "pending_confirm":
            if rec.bot_id not in self.cfg.bots:
                return f"任务 #{rec.task_id} 尚未绑定有效项目 Bot（当前：{rec.bot_id}），请先回复 `切换 #{rec.task_id} <bot_id>`。"
            self.state.update_task(rec.task_id, status="running")
            res = self.brain.run_bot_task(
                rec.bot_id,
                rec.raw_text,
                ephemeral=False,
                dry_run=self.dry_run,
            )
            if res.ok:
                draft = (res.stdout or "(无文本输出)").strip()
                self.state.update_task(rec.task_id, status="awaiting_delivery", draft_reply=draft)
                return (
                    f"任务 **#{rec.task_id}** 已由 `{rec.bot_id}` 执行完成（隔离目录：`{res.isolated_home}`）。\n\n"
                    f"--- 结果预览 ---\n{draft[:1200]}\n\n"
                    f"回复 `确认 #{rec.task_id}` 将结果发回原群，或回复 `取消 #{rec.task_id}` 仅本地留存。"
                )
            err = (res.stderr or res.stdout or f"exit={res.exit_code}").strip()
            self.state.update_task(rec.task_id, status="failed", draft_reply=err)
            return f"任务 **#{rec.task_id}** 执行失败：\n{err[:800]}"

        if rec.status == "awaiting_delivery":
            origin = IncomingEvent(
                platform=rec.platform,
                chat_id=rec.source_chat_id,
                chat_type="group",
                message_id=rec.source_message_id,
                sender_name=rec.sender_name,
                text=rec.raw_text,
                thread_id=rec.thread_id,
            )
            self.platform.reply(origin, rec.draft_reply)
            self.state.update_task(rec.task_id, status="delivered")
            return f"任务 **#{rec.task_id}** 已发回原会话 `{rec.source_chat_id}` 并标记完成。"

        return f"任务 #{rec.task_id} 当前状态为 `{rec.status}`，无需再次确认。"

    def _send_or_update_owner(
        self,
        status_mid: Optional[str],
        title: str,
        body: str,
        template: str = "blue",
    ) -> None:
        updater = getattr(self.platform, "update_owner_card", None)
        if status_mid and callable(updater):
            try:
                if updater(status_mid, title, body, template=template):
                    return
            except Exception:
                pass
        try:
            self.platform.send_to_owner(title, body, template=template)  # type: ignore[call-arg]
        except TypeError:
            self.platform.send_to_owner(title, body)

    def _send_status_card(self, title: str, body: str) -> Optional[str]:
        try:
            return self.platform.send_to_owner(title, body, template="orange")  # type: ignore[call-arg]
        except TypeError:
            self.platform.send_to_owner(title, body)
            return None

    def _handle_open_group_request(self, event: IncomingEvent) -> Optional[str]:
        """Allow any member in an allowlisted open group to interact with the bot directly."""
        cleaned = re.sub(r"@\S+", "", event.text).strip()
        if not cleaned:
            return None

        send_card = getattr(self.platform, "send_group_card", None)
        updater = getattr(self.platform, "update_owner_card", None)

        def _post(title: str, body: str, template: str = "blue", reply_to: Optional[str] = None) -> Optional[str]:
            if callable(send_card):
                return send_card(event.chat_id, title, body, template=template, reply_to=reply_to)
            self.platform.reply(event, f"【{title}】\n{body}")
            return None

        def _finish(mid: Optional[str], title: str, body: str, template: str = "blue") -> None:
            if mid and callable(updater):
                try:
                    if updater(mid, title, body, template=template):
                        return
                except Exception:
                    pass
            _post(title, body, template=template, reply_to=event.message_id)

        if cleaned.lower() in {"/new", "新对话", "清空上下文", "reset"}:
            n = self.state.clear_chat_history(event.chat_id)
            msg = f"已为本群开启新对话（清理了 {n} 条上下文）。"
            _post("agent-hub", msg, template="blue", reply_to=event.message_id)
            return msg

        history_text = self.state.format_recent_history(event.chat_id, limit=10)
        if event.quoted_text:
            group_ctx = f"[本群最新群聊记录（仅当前群）]\n{event.quoted_text}"
            history_text = f"{history_text}\n\n{group_ctx}".strip() if history_text else group_ctx
        self.state.append_chat_turn(event.chat_id, "user", f"[{event.sender_name}] {cleaned}")

        spec, _, _ = self.brain.route_event(event)
        status_mid = _post(
            "⏳ 思考中…" if not spec else f"⏳ 正在处理 · {spec.id}",
            f"已收到 **{event.sender_name}** 的消息，正在调用 AI 处理，请稍候…",
            template="orange",
            reply_to=event.message_id,
        )

        if spec:
            res = self.brain.run_bot_task(spec.id, cleaned, ephemeral=True, dry_run=self.dry_run, history_text=history_text)
            title_ok = f"agent-hub · {spec.name}"
        else:
            res = self.brain.run_master_chat(cleaned, dry_run=self.dry_run, history_text=history_text)
            title_ok = "agent-hub · AI 助理"

        if res.ok:
            body = (res.stdout or "(无回复)").strip()[:2800]
            self.state.append_chat_turn(event.chat_id, "assistant", body[:2000])
            _finish(status_mid, title_ok, body, template="blue")
            return body
        err = (res.stderr or res.stdout or f"exit={res.exit_code}").strip()
        fail_body = f"处理失败：\n```\n{err[:1000]}\n```"
        _finish(status_mid, "❌ 处理异常", fail_body, template="red")
        return fail_body

    def _handle_owner_direct_request(self, event: IncomingEvent) -> str:
        """Handle direct owner prompts in Master Brain P2P with multi-turn context & live status card."""
        history_text = self.state.format_recent_history(event.chat_id, limit=10)
        self.state.append_chat_turn(event.chat_id, "user", event.text)

        spec, confidence, reason = self.brain.route_event(event)
        if spec:
            status_mid = self._send_status_card(
                f"⏳ 正在执行 · {spec.id}",
                f"已路由给隔离项目 Bot **`{spec.id}`**（{spec.name}，{reason}），正在独立环境中干活，请稍候…",
            )
            res = self.brain.run_bot_task(
                spec.id,
                event.text,
                ephemeral=True,
                dry_run=self.dry_run,
                history_text=history_text,
            )
            if res.ok:
                out = (res.stdout or "(无文本输出)").strip()
                reply_body = f"**执行项目**：`{spec.id}`（{spec.name}）\n\n{out[:2500]}"
                self.state.append_chat_turn(event.chat_id, "assistant", out[:2000])
                self._send_or_update_owner(status_mid, f"✅ 执行完成 · {spec.id}", reply_body, template="green")
                return reply_body
            err = (res.stderr or res.stdout or f"exit={res.exit_code}").strip()
            reply_body = f"**执行项目**：`{spec.id}` 执行失败\n\n```\n{err[:1200]}\n```"
            self.state.append_chat_turn(event.chat_id, "assistant", f"[执行失败] {err[:600]}")
            self._send_or_update_owner(status_mid, f"❌ 执行失败 · {spec.id}", reply_body, template="red")
            return reply_body

        # General / cross-project conversation: instant "thinking" status card -> update in-place with real AI reply
        status_mid = self._send_status_card(
            "⏳ agent-hub · 主脑思考中…",
            "已收到你的消息，正在结合上下文调用隔离主脑模型处理，请稍候…",
        )
        res = self.brain.run_master_chat(event.text, dry_run=self.dry_run, history_text=history_text)
        if res.ok:
            body = (res.stdout or "(无回复)").strip()[:2800]
            self.state.append_chat_turn(event.chat_id, "assistant", body[:2000])
            self._send_or_update_owner(status_mid, "agent-hub · 主脑", body, template="blue")
            return body
        err = (res.stderr or res.stdout or f"exit={res.exit_code}").strip()
        body = f"主脑调用底层模型失败：\n```\n{err[:1000]}\n```"
        self.state.append_chat_turn(event.chat_id, "assistant", f"[调用失败] {err[:600]}")
        self._send_or_update_owner(status_mid, "❌ 主脑异常", body, template="red")
        return body

    def _is_owner_control_chat(self, event: IncomingEvent) -> bool:
        if event.chat_type == "cli":
            return True
        if self.cfg.feishu.owner_chat_id and event.chat_id == self.cfg.feishu.owner_chat_id:
            return True
        return False

    def _try_handle_owner_command(self, text: str, chat_id: str = "") -> Optional[str]:
        s = text.strip()
        if s.lower() in {"/new", "新对话", "清空上下文", "reset"}:
            cleared = self.state.clear_chat_history(chat_id) if chat_id else 0
            return f"已开启新对话（清理了 {cleared} 条历史上下文）。"
        m_reply = re.match(r"^(?:回复|reply)\s+#?(T\d+)\s+(.+)$", s, re.I | re.S)
        if m_reply:
            tid = m_reply.group(1).upper()
            custom_text = m_reply.group(2).strip()
            rec = self.state.get_task(tid)
            if not rec:
                return f"未找到任务 #{tid}"
            origin = IncomingEvent(
                platform=rec.platform,
                chat_id=rec.source_chat_id,
                chat_type="group",
                message_id=rec.source_message_id,
                sender_name=rec.sender_name,
                text=rec.raw_text,
                thread_id=rec.thread_id,
            )
            self.platform.reply(origin, custom_text)
            self.state.update_task(tid, status="delivered", draft_reply=custom_text)
            return f"已按你的自定义文案回复原会话 `{rec.source_chat_id}`（任务 **#{tid}** 已完成）。"

        m_ok = re.match(r"^(?:确认|ok|approve)\s+#?(T\d+)$", s, re.I)
        if m_ok:
            return self.approve_task(m_ok.group(1))

        m_cancel = re.match(r"^(?:取消|cancel)\s+#?(T\d+)$", s, re.I)
        if m_cancel:
            tid = m_cancel.group(1).upper()
            rec = self.state.get_task(tid)
            if not rec:
                return f"未找到任务 #{tid}"
            self.state.update_task(tid, status="cancelled")
            return f"已取消任务 #{tid}。"

        m_switch = re.match(r"^(?:切换|switch)\s+#?(T\d+)\s+([a-zA-Z0-9_-]+)$", s, re.I)
        if m_switch:
            tid, new_bot = m_switch.group(1).upper(), m_switch.group(2)
            if new_bot not in self.cfg.bots:
                return f"未知项目 Bot `{new_bot}`，可用：{', '.join(sorted(self.cfg.bots.keys()))}"
            self.state.update_task(tid, bot_id=new_bot, status="pending_confirm")
            return f"已将任务 #{tid} 改派给 `{new_bot}`。回复 `确认 #{tid}` 开始执行。"

        if s.lower() in {"状态", "status", "tasks"}:
            tasks = self.state.list_tasks(limit=10)
            if not tasks:
                return "当前没有任务记录。"
            lines = ["当前最近任务："]
            for t in tasks:
                lines.append(f"- **#{t.task_id}** [{t.status}] `{t.bot_id}` · {t.raw_text[:40]}")
            return "\n".join(lines)

        return None

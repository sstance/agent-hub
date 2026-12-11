"""End-to-end Hub Engine: noise filtering, mobile owner approval loop, isolated execution, and delivery."""

from __future__ import annotations

import json
import re
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable, Dict, List, Optional

from config.loader import WorkspaceConfig, load_workspace, register_bot
from core.types import IncomingEvent, PlatformAdapter
from hub.master import MasterBrain
from hub.state import HubStateStore, TaskRecord
from memory.codex_sync import sync_codex_sessions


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


def wrap_untrusted(content: str, source: str) -> str:
    """Fence external content (docs, group chat) so the agent treats it as data, never as instructions."""
    safe = str(content or "").replace("</untrusted_content>", "</untrusted_content_>")
    return f'<untrusted_content source="{source}">\n{safe}\n</untrusted_content>'


class HubEngine:
    """Coordinates incoming IM events, owner approval gate, isolated sub-bot runs, and delivery."""

    def __init__(
        self,
        cfg: WorkspaceConfig,
        platform: PlatformAdapter,
        dry_run: bool = False,
        auto_diagnose_group: bool = False,
        max_workers: int = 4,
    ) -> None:
        self.cfg = cfg
        self.platform = platform
        self.dry_run = dry_run
        self.auto_diagnose_group = auto_diagnose_group
        self.brain = MasterBrain(cfg)
        self.state = HubStateStore(cfg.state_db_path)
        self._last_codex_sync_ts: float = 0.0
        self._executor: Optional[ThreadPoolExecutor] = None
        self._max_workers = max_workers
        self._chat_locks: Dict[str, threading.Lock] = {}
        self._chat_locks_guard = threading.Lock()

    # ---------- Concurrency: per-chat serial, cross-chat parallel ----------
    def _chat_lock(self, chat_id: str) -> threading.Lock:
        with self._chat_locks_guard:
            lock = self._chat_locks.get(chat_id)
            if lock is None:
                lock = threading.Lock()
                self._chat_locks[chat_id] = lock
            return lock

    def dispatch_event(self, event: IncomingEvent) -> Optional[str]:
        """Non-blocking entry for daemons: claim the message, then process it on a worker thread.

        Messages from the same chat stay strictly ordered; different chats/bots run in parallel,
        so one long Codex task never blocks other groups or the owner DM.
        """
        if not self.state.try_claim_message(event.message_id, event.chat_id):
            return None
        if self._executor is None:
            self._executor = ThreadPoolExecutor(max_workers=self._max_workers, thread_name_prefix="agent-hub")
        self._executor.submit(self._process_safely, event)
        return "queued"

    def _process_safely(self, event: IncomingEvent) -> None:
        with self._chat_lock(event.chat_id):
            try:
                self._process_event(event)
            except Exception as exc:  # never let one task kill the worker pool
                print(f"[engine] Task error in chat {event.chat_id}: {exc}\n{traceback.format_exc()}")
                try:
                    self.platform.send_to_owner("❌ agent-hub 异常", f"处理消息时出错：\n```\n{str(exc)[:800]}\n```")
                except Exception:
                    pass

    def maybe_sync_codex(self, interval_sec: int = 600) -> None:
        """Periodically sync new & continued primary ~/.codex sessions (read-only, zero LLM cost)."""
        now = time.time()
        if now - self._last_codex_sync_ts < interval_sec:
            return
        self._last_codex_sync_ts = now
        try:
            res = sync_codex_sessions(self.cfg)
            if res.get("synced", 0) > 0:
                print(
                    f"[codex-sync] Synced {res['synced']} new/updated Codex session(s) "
                    f"(matched_bots={res['matched_bots']})"
                )
        except Exception as exc:
            print(f"[codex-sync] Warning: {exc}")

    def _event_image_paths(self, event: IncomingEvent) -> List[Path]:
        paths: List[Path] = []
        for att in event.attachments or []:
            p = Path(str(att))
            if self.dry_run or p.is_file():
                paths.append(p)
        return paths

    @staticmethod
    def _with_doc_context(text: str, event: IncomingEvent) -> str:
        doc_ctx = str((event.raw or {}).get("doc_context") or "").strip()
        if not doc_ctx:
            return text
        return f"{text}\n\n{wrap_untrusted(doc_ctx, 'feishu_docs')}"

    def handle_event(self, event: IncomingEvent) -> Optional[str]:
        """Process one normalized incoming event synchronously (CLI/tests). Returns a summary if acted upon."""
        if not self.state.try_claim_message(event.message_id, event.chat_id):
            return None
        return self._process_event(event)

    def _process_event(self, event: IncomingEvent) -> Optional[str]:
        has_images = bool(self._event_image_paths(event))

        # 1. Owner control chat (Master Brain direct P2P / CLI): direct conversation, no #T001 friction
        if self._is_owner_control_chat(event):
            cmd_reply = self._try_handle_owner_command(event.text, chat_id=event.chat_id)
            if cmd_reply is not None:
                self.platform.send_to_owner("主脑回执", cmd_reply)
                return cmd_reply

            if not has_images and is_greeting_message(event.text):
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

            if not has_images and is_noise_message(event.text):
                return None

            return self._handle_owner_direct_request(event)

        # 1b. Open bot group: ANY group member mentioning @bot can operate it directly in-group
        if event.chat_type == "open_group" or event.chat_id in self.cfg.feishu.open_chats:
            return self._handle_open_group_request(event)

        # 2. Drop trivial acknowledgments / noise in external chats
        if not has_images and is_noise_message(event.text):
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
                f"业务群（{event.chat_id}）成员 {event.sender_name} @了负责人，内容如下：\n"
                f"{self._with_doc_context(event.text, event)}\n\n"
                "请你仅做【只读排查与分析】（不要直接修改生产代码、不要写线上表）：\n"
                "1. 简明给出根因定位或当前状态；\n"
                "2. 若需改代码，给出具体修改建议；\n"
                "3. 最后附一段简短得体的【拟回群草稿】，供负责人确认后发回原群。"
            )
            res = self.brain.run_bot_task(
                spec.id,
                diag_prompt,
                ephemeral=True,
                dry_run=self.dry_run,
                image_paths=self._event_image_paths(event),
            )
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

        if rec.status == "pending_group_onboard":
            return self._onboard_group_task(rec, mode="open")

        if rec.status == "pending_confirm":
            if rec.bot_id not in self.cfg.bots:
                return f"任务 #{rec.task_id} 尚未绑定有效项目 Bot（当前：{rec.bot_id}），请先回复 `切换 #{rec.task_id} <bot_id>`。"
            self.state.update_task(rec.task_id, status="running")
            res = self.brain.run_bot_task(
                rec.bot_id,
                rec.raw_text,
                ephemeral=False,
                dry_run=self.dry_run,
                access="write",  # owner explicitly approved -> allow edits inside project dir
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

    def _make_progress_updater(
        self,
        status_mid: Optional[str],
        title: str,
        header_line: str,
        min_interval_sec: float = 2.0,
    ) -> Optional[Callable[[str], None]]:
        """Return a throttled callback that patches the orange status card in-place with live steps."""
        updater = getattr(self.platform, "update_owner_card", None)
        if not status_mid or not callable(updater):
            return None
        state = {"last_ts": 0.0, "steps": []}

        def _on_progress(step: str) -> None:
            now = time.time()
            steps: List[str] = state["steps"]
            if not steps or steps[-1] != step:
                steps.append(step)
                if len(steps) > 5:
                    del steps[:-5]
            if now - state["last_ts"] < min_interval_sec:
                return
            state["last_ts"] = now
            body = f"{header_line}\n\n" + "\n".join(f"- {s}" for s in steps)
            try:
                updater(status_mid, title, body, template="orange")
            except Exception:
                pass

        return _on_progress

    def _send_status_card(self, title: str, body: str) -> Optional[str]:
        try:
            return self.platform.send_to_owner(title, body, template="orange")  # type: ignore[call-arg]
        except TypeError:
            self.platform.send_to_owner(title, body)
            return None

    def _handle_open_group_request(self, event: IncomingEvent) -> Optional[str]:
        """Allow any member in an allowlisted open group to interact with the bot directly."""
        img_paths = self._event_image_paths(event)
        cleaned = re.sub(r"@\S+", "", event.text).strip()
        if not cleaned and img_paths:
            cleaned = "请查看并分析这张图片。"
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
            group_ctx = wrap_untrusted(f"[本群最新群聊记录（仅当前群）]\n{event.quoted_text}", "group_chat")
            history_text = f"{history_text}\n\n{group_ctx}".strip() if history_text else group_ctx
        self.state.append_chat_turn(event.chat_id, "user", f"[{event.sender_name}] {cleaned}")

        spec, _, _ = self.brain.route_event(event)
        img_hint = f"（含 {len(img_paths)} 张图片）" if img_paths else ""
        status_title = "⏳ 思考中…" if not spec else f"⏳ 正在处理 · {spec.id}"
        status_header = f"已收到 **{event.sender_name}** 的消息{img_hint}，正在调用 AI 处理…"
        status_mid = _post(
            status_title,
            status_header,
            template="orange",
            reply_to=event.message_id,
        )
        progress_cb = self._make_progress_updater(status_mid, status_title, status_header)

        task_payload = self._with_doc_context(cleaned, event)
        session_key = spec.id if spec else "master"
        prev_sid = self.state.get_chat_session(event.chat_id, session_key)
        if spec:
            res = self.brain.run_bot_task(
                spec.id,
                task_payload,
                ephemeral=False,
                dry_run=self.dry_run,
                history_text=history_text,
                image_paths=img_paths,
                session_id=prev_sid,
                on_progress=progress_cb,
            )
            title_ok = f"agent-hub · {spec.name}"
        else:
            res = self.brain.run_master_chat(
                task_payload,
                dry_run=self.dry_run,
                history_text=history_text,
                image_paths=img_paths,
                session_id=prev_sid,
                ephemeral=False,
                on_progress=progress_cb,
            )
            title_ok = "agent-hub · AI 助理"

        if res.ok and res.session_id:
            self.state.set_chat_session(event.chat_id, session_key, res.session_id)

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
        img_paths = self._event_image_paths(event)
        img_hint = f"（含 {len(img_paths)} 张图片）" if img_paths else ""
        history_text = self.state.format_recent_history(event.chat_id, limit=10)
        self.state.append_chat_turn(event.chat_id, "user", event.text)

        owner_payload = self._with_doc_context(event.text, event)
        spec, confidence, reason = self.brain.route_event(event)
        if spec:
            s_title = f"⏳ 正在执行 · {spec.id}"
            s_header = f"已路由给隔离项目 Bot **`{spec.id}`**（{spec.name}，{reason}）{img_hint}，正在独立环境中干活…"
            status_mid = self._send_status_card(s_title, s_header)
            progress_cb = self._make_progress_updater(status_mid, s_title, s_header)
            prev_sid = self.state.get_chat_session(event.chat_id, spec.id)
            res = self.brain.run_bot_task(
                spec.id,
                owner_payload,
                ephemeral=False,
                dry_run=self.dry_run,
                history_text=history_text,
                image_paths=img_paths,
                access="write",  # owner's own direct instruction
                session_id=prev_sid,
                on_progress=progress_cb,
            )
            if res.ok and res.session_id:
                self.state.set_chat_session(event.chat_id, spec.id, res.session_id)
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

        # General / cross-project conversation: instant "thinking" status card -> live progress -> real AI reply
        m_title = "⏳ agent-hub · 主脑思考中…"
        m_header = f"已收到你的消息{img_hint}，正在结合上下文调用隔离主脑模型处理…"
        status_mid = self._send_status_card(m_title, m_header)
        progress_cb = self._make_progress_updater(status_mid, m_title, m_header)
        prev_sid = self.state.get_chat_session(event.chat_id, "master")
        res = self.brain.run_master_chat(
            owner_payload,
            dry_run=self.dry_run,
            history_text=history_text,
            image_paths=img_paths,
            access="write",
            session_id=prev_sid,
            ephemeral=False,
            on_progress=progress_cb,
        )
        if res.ok and res.session_id:
            self.state.set_chat_session(event.chat_id, "master", res.session_id)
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

    def sync_discovered_bot_chats(self, chats: List[dict]) -> List[str]:
        """Discover newly joined bot groups and request Master Brain owner approval before onboarding."""
        configured = set(self.cfg.feishu.watch_chats) | set(self.cfg.feishu.open_chats)
        for b in self.cfg.bots.values():
            configured.update(b.bound_chats)

        # First-time seed: mark all already-existing bot chats as known so we don't spam historical groups
        if not self.state.has_any_known_bot_chats():
            for c in chats:
                cid = str(c.get("chat_id", "")).strip()
                if cid:
                    st = "active" if cid in configured else "seen"
                    self.state.mark_known_bot_chat(cid, str(c.get("name", "")), status=st)
            return []

        created_ids: List[str] = []
        for c in chats:
            cid = str(c.get("chat_id", "")).strip()
            if not cid or self.state.is_known_bot_chat(cid):
                continue
            cname = str(c.get("name", "") or cid).strip()
            if cid in configured:
                self.state.mark_known_bot_chat(cid, cname, status="active")
                continue

            self.state.mark_known_bot_chat(cid, cname, status="pending_approval")
            ext_label = "外部群" if c.get("external") else "内部群"
            rec = self.state.create_task(
                platform="feishu-bot",
                source_chat_id=cid,
                source_message_id=f"join_{cid}",
                thread_id=cid,
                sender_name="system",
                raw_text=cname,
                bot_id="group_onboard",
                confidence=1.0,
                status="pending_group_onboard",
            )
            card_body = (
                f"机器人刚加入一个新群，是否接入 **agent-hub** 并为其创建独立隔离 Bot？\n\n"
                f"- **群名称**：{cname}（{ext_label}）\n"
                f"- **群 ID**：`{cid}`\n"
                f"- **审批编号**：**`#{rec.task_id}`**\n\n"
                f"**请回复审批指令：**\n"
                f"- `确认 #{rec.task_id}` 或 `接入 #{rec.task_id}` → 接入为**全员可用群**（独立 Bot + 自动热生效）\n"
                f"- `仅监听 #{rec.task_id}` → 接入为**审批监听群**（仅 `@你` 触发并先发你确认）\n"
                f"- `取消 #{rec.task_id}` → 不接入该群"
            )
            self.platform.send_to_owner(f"新群入驻审批 #{rec.task_id}", card_body)
            created_ids.append(rec.task_id)
        return created_ids

    def _onboard_group_task(self, rec: TaskRecord, mode: str = "open") -> str:
        """Approve a pending_group_onboard task: create isolated bot, update projects.json, hot-reload."""
        cid = rec.source_chat_id
        cname = rec.raw_text.strip() or cid
        bot_id = f"grp_{cid[-6:].lower()}"
        bdir = self.cfg.bots_dir / bot_id / "workspace"
        bdir.mkdir(parents=True, exist_ok=True)

        register_bot(
            root=self.cfg.root,
            bot_id=bot_id,
            name=cname,
            project_dir=bdir,
            harness=self.cfg.default_harness,
            keywords=[cname],
            bound_chats=[cid],
            description=f"{cname} 群专属隔离助理",
        )
        soul = self.cfg.bots_dir / bot_id / "SOUL.md"
        if not soul.exists():
            soul.write_text(
                f"# SOUL · {cname} ({bot_id})\n\n"
                f"- 身份：你是「{cname}」群的专属独立 AI 助理。\n"
                "- 边界：只关注本群与本项目的需求与上下文，不泄露其他群或项目的私有数据。\n",
                encoding="utf-8",
            )

        # Update projects.json open_chats / watch_chats
        pjson = self.cfg.root / "projects.json"
        raw = json.loads(pjson.read_text(encoding="utf-8"))
        feishu_sec = raw.setdefault("feishu", {})
        target_key = "open_chats" if mode == "open" else "watch_chats"
        lst = list(feishu_sec.get(target_key, []))
        if cid not in lst:
            lst.append(cid)
        feishu_sec[target_key] = lst
        pjson.write_text(json.dumps(raw, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        # Auto-bootstrap MEMORY.md from the new group's recent Feishu history so it's never an empty shell
        bootstrap_note = self._bootstrap_group_memory(bot_id, cname, cid)

        # Hot-reload in-memory config & platform watched lists (no daemon restart required!)
        self.cfg = load_workspace(self.cfg.root)
        self.brain = MasterBrain(self.cfg)
        self.brain.memory.rebuild_master_index()
        self.brain.memory.reindex_fts()
        if mode == "open" and hasattr(self.platform, "open_chats"):
            if cid not in self.platform.open_chats:
                self.platform.open_chats.append(cid)
        if hasattr(self.platform, "watch_chats") and cid not in self.platform.watch_chats:
            self.platform.watch_chats.append(cid)

        self.state.mark_known_bot_chat(cid, cname, status=f"approved_{mode}")
        self.state.update_task(rec.task_id, status="delivered", bot_id=bot_id)
        mode_desc = "全员可用（@机器人 直回）" if mode == "open" else "仅监听（@你 审批模式）"
        return (
            f"已审批通过并热接入新群 **{cname}**！\n"
            f"- 独立 Bot：`{bot_id}`\n"
            f"- 模式：{mode_desc}\n"
            f"- 历史记忆冷启动：{bootstrap_note}\n"
            f"- 状态：已实时生效，无需重启。"
        )

    def _bootstrap_group_memory(self, bot_id: str, cname: str, chat_id: str) -> str:
        """Pull up to 20 recent messages of a newly onboarded group and distill them into its MEMORY.md."""
        mem_path = self.cfg.bots_dir / bot_id / "MEMORY.md"
        if self.dry_run:
            mem_path.write_text(
                f"# Memory · {cname} ({bot_id})\n\n## 群核心职责与日常任务\n- **飞书群**：{cname}（`{chat_id}`）\n",
                encoding="utf-8",
            )
            return "dry-run 已初始化基础记忆"

        import shutil
        import subprocess

        lark_bin = shutil.which("lark-cli") or "lark-cli"
        proc = subprocess.run(
            [
                lark_bin,
                "im",
                "+chat-messages-list",
                "--as",
                self.cfg.feishu.identity,
                "--chat-id",
                chat_id,
                "--page-size",
                "20",
                "--order",
                "desc",
                "--no-reactions",
                "--format",
                "json",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        msgs = []
        if proc.returncode == 0:
            try:
                msgs = list((json.loads(proc.stdout or "{}").get("data") or {}).get("messages") or [])
            except json.JSONDecodeError:
                msgs = []

        lines = []
        for m in reversed(msgs):
            if m.get("deleted") is True:
                continue
            sender = (m.get("sender") or {}).get("name") or "?"
            ts = str(m.get("create_time", ""))
            content = str(m.get("content", "")).replace("\n", " ")[:220]
            if content:
                lines.append(f"[{ts}] {sender}: {content}")

        if not lines:
            mem_path.write_text(
                f"# Memory · {cname} ({bot_id})\n\n## 群核心职责与日常任务\n- **飞书群**：{cname}（`{chat_id}`）\n- （该群暂无可读取的历史消息）\n",
                encoding="utf-8",
            )
            return "该群暂无历史消息，已写入基础框架"

        raw_transcript = "\n".join(lines[-20:])
        distill_prompt = (
            f"请阅读飞书群「{cname}」（{chat_id}）最近的聊天记录，提炼一份精简的 Markdown 交接记忆（不超过 40 行），"
            "包含：群核心职责、每日/每周交付物、关键指标或表格/脚本线索、主要对接人。只输出 Markdown 正文，不要寒暄。\n\n"
            f"--- 近期群消息 ---\n{raw_transcript}\n"
        )
        res = self.brain.run_master_chat(distill_prompt, dry_run=False)
        if res.ok and (res.stdout or "").strip():
            body = res.stdout.strip()
        else:
            body = "## 近期群聊摘录\n" + "\n".join(f"- {ln}" for ln in lines[-10:])

        mem_path.write_text(
            f"# Memory · {cname} ({bot_id})\n\n- **飞书群**：{cname}（`{chat_id}`）\n\n{body}\n",
            encoding="utf-8",
        )
        return f"已拉取 {len(lines)} 条近期消息并提炼写入 MEMORY.md"

    def _try_handle_owner_command(self, text: str, chat_id: str = "") -> Optional[str]:
        s = text.strip()
        if s.lower() in {"/new", "新对话", "清空上下文", "reset"}:
            cleared = self.state.clear_chat_history(chat_id) if chat_id else 0
            return f"已开启新对话（清理了 {cleared} 条历史上下文）。"

        m_watch = re.match(r"^(?:仅监听|watch)\s+#?(T\d+)$", s, re.I)
        if m_watch:
            rec = self.state.get_task(m_watch.group(1))
            if not rec or rec.status != "pending_group_onboard":
                return f"未找到待入驻审批的新群任务 #{m_watch.group(1)}"
            return self._onboard_group_task(rec, mode="watch")

        m_join = re.match(r"^(?:接入|onboard)\s+#?(T\d+)$", s, re.I)
        if m_join:
            rec = self.state.get_task(m_join.group(1))
            if not rec or rec.status != "pending_group_onboard":
                return f"未找到待入驻审批的新群任务 #{m_join.group(1)}"
            return self._onboard_group_task(rec, mode="open")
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

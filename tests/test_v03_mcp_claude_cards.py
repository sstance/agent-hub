"""End-to-end tests for v0.3: native Stdio MCP server, Claude Code CLAUDE_CONFIG_DIR isolation, Feishu Interactive Cards, and morning digest push."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from pathlib import Path

import agents  # noqa: F401
import channels  # noqa: F401
from agents.claude_code import ClaudeCodeAdapter
from channels.feishu_bot import (
    FeishuBotPlatform,
    build_approval_card,
    build_morning_digest_card,
    parse_card_action_event,
)
from config.loader import init_workspace, load_workspace, register_bot
from core.registry import list_agents, list_platforms
from core.types import ScheduleJob
from hub.engine import HubEngine
from hub.master import MasterBrain
from mcp.server import MasterMcpServer
from scheduler.runner import MorningScheduler


class TestV03McpClaudeCards(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "ws"
        init_workspace(self.root, with_demo=False)
        p_alpha = Path(self.tmp.name) / "proj_alpha"
        p_beta = Path(self.tmp.name) / "proj_beta"
        p_alpha.mkdir()
        p_beta.mkdir()
        register_bot(self.root, "alpha", "Alpha Analytics", p_alpha, harness="claude", keywords=["alpha"])
        register_bot(self.root, "beta", "Beta Billing", p_beta, harness="codex", keywords=["beta"])

        pjson = self.root / "projects.json"
        data = json.loads(pjson.read_text(encoding="utf-8"))
        data["codex_homes_root"] = str(Path(self.tmp.name) / "isolated_homes")
        data["feishu"]["owner_name"] = "Alex"
        data["feishu"]["owner_chat_id"] = "oc_owner_dm"
        pjson.write_text(json.dumps(data), encoding="utf-8")

        self.cfg = load_workspace(self.root)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_claude_code_isolated_home_and_dry_run(self) -> None:
        self.assertIn("claude", list_agents())
        fake_primary = Path(self.tmp.name) / "fake_primary_claude"
        fake_primary.mkdir()
        (fake_primary / "settings.json").write_text('{"theme":"dark"}', encoding="utf-8")
        (fake_primary / "history.jsonl").write_text("DO_NOT_LINK", encoding="utf-8")

        iso_home = Path(self.tmp.name) / "iso_claude_alpha"
        adapter = ClaudeCodeAdapter(primary_home=fake_primary)
        adapter.prepare_isolated_home(iso_home)

        self.assertTrue((iso_home / "settings.json").exists())
        self.assertFalse((iso_home / "history.jsonl").exists())

        brain = MasterBrain(self.cfg)
        res = brain.run_bot_task("alpha", "check pipeline", ephemeral=True, dry_run=True)
        self.assertTrue(res.ok)
        self.assertIn("CLAUDE_CONFIG_DIR=", res.stdout)
        self.assertIn("--no-session-persistence", res.command)

    def test_native_stdio_mcp_server_ndjson_and_content_length(self) -> None:
        srv = MasterMcpServer(self.cfg)

        # 1. NDJSON stdio session: initialize -> tools/list -> record_memory -> ask_master
        reqs = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "record_memory",
                    "arguments": {"bot_id": "beta", "note": "Stripe webhook requires raw body HMAC check."},
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "ask_master",
                    "arguments": {"from_bot": "alpha", "query": "Stripe webhook HMAC", "max_chars": 300},
                },
            },
        ]
        stdin = io.StringIO("\n".join(json.dumps(r) for r in reqs) + "\n")
        stdout = io.StringIO()
        srv.serve_stdio(stdin=stdin, stdout=stdout)

        responses = [json.loads(line) for line in stdout.getvalue().strip().splitlines()]
        self.assertEqual(len(responses), 4)  # notification produces no response
        self.assertEqual(responses[0]["result"]["serverInfo"]["name"], "agent-hub-master")
        tool_names = [t["name"] for t in responses[1]["result"]["tools"]]
        self.assertEqual(tool_names, ["ask_master", "list_bots", "record_memory", "upsert_memory", "search_memory"])
        self.assertFalse(responses[2]["result"]["isError"])
        ask_payload = json.loads(responses[3]["result"]["content"][0]["text"])
        self.assertIn("Stripe webhook", ask_payload["answer"])
        self.assertIn("bots/beta/MEMORY.md", ask_payload["sources"])

        # 2. Content-Length framed request
        body = json.dumps({"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": {"name": "list_bots", "arguments": {}}})
        framed = f"Content-Length: {len(body.encode('utf-8'))}\r\n\r\n{body}"
        out2 = io.StringIO()
        srv.serve_stdio(stdin=io.StringIO(framed), stdout=out2)
        raw_out = out2.getvalue()
        self.assertTrue(raw_out.startswith("Content-Length:"))
        resp_body = json.loads(raw_out.split("\r\n\r\n", 1)[1])
        bots_list = json.loads(resp_body["result"]["content"][0]["text"])
        self.assertEqual({b["id"] for b in bots_list}, {"alpha", "beta"})

    def test_handoff_memory_crud_200_line_cap_and_fts5_recall(self) -> None:
        brain = MasterBrain(self.cfg)
        mem = brain.memory

        # 1. Mem0-style CRUD upsert overwrites conflicting fact instead of leaving duplicates
        _, act1 = mem.upsert_fact("alpha", "测试群", "旧测试群A")
        self.assertEqual(act1, "added")
        _, act2 = mem.upsert_fact("alpha", "测试群", "新测试群B")
        self.assertEqual(act2, "updated")
        raw = mem.read_bot_memory("alpha")
        self.assertIn("新测试群B", raw)
        self.assertNotIn("旧测试群A", raw)

        # 2. CJK-safe SQLite FTS5 recall finds the updated fact and topic files
        mem.write_topic_memory("alpha", "feishu-rules", "# 飞书规则\n所有写表后必须逐格回读。")
        hits = mem.search_fts("新测试群B", bot_id="alpha")
        self.assertTrue(any("新测试群B" in h.snippet for h in hits))
        topic_hits = mem.search_fts("逐格回读", bot_id="alpha")
        self.assertTrue(any("memory/feishu-rules.md" in h.source for h in topic_hits))

        # 3. Hard 200-line cap archives overflow into memory/archive-YYYY-MM.md
        p = mem.bot_memory_path("beta")
        p.write_text("# Memory · beta\n" + "\n".join(f"- line {i}" for i in range(230)) + "\n", encoding="utf-8")
        archived = mem.archive_overflow("beta", max_lines=200)
        self.assertGreater(archived, 0)
        self.assertLessEqual(len(mem.read_bot_memory("beta").splitlines()), 200)

        # 4. Upkeep dry-run refreshes index cleanly
        rep = brain.run_memory_upkeep(bot_id="alpha", dry_run=True)
        self.assertGreater(rep["fts_docs"], 0)

        # 5. Daily visual recap card & archive generation
        from scheduler.daily_recap import generate_daily_recap

        recap = generate_daily_recap(self.cfg, target_date="2026-12-11", dry_run=True)
        self.assertEqual(recap["card"]["header"]["template"], "indigo")
        self.assertEqual(recap["card"]["elements"][0]["tag"], "column_set")
        self.assertTrue(Path(recap["archive_path"]).exists())

    def test_feishu_bot_interactive_cards_and_callback_routing(self) -> None:
        self.assertIn("feishu-bot", list_platforms())
        card = build_approval_card("T001", "新任务待确认 #T001", "内容：检查指标", bot_id="alpha")
        self.assertEqual(card["header"]["template"], "blue")
        actions = card["elements"][-1]["actions"]
        self.assertEqual(actions[0]["value"]["action"], "approve")
        self.assertEqual(actions[1]["value"]["action"], "cancel")

        # Parse card button click into owner control command and drive HubEngine
        cb_payload = {
            "header": {"event_id": "evt_btn_1"},
            "event": {
                "operator": {"open_id": "ou_owner"},
                "action": {"value": {"action": "approve", "task_id": "T001"}},
            },
        }
        ev = parse_card_action_event(cb_payload, owner_chat_id="oc_owner_dm")
        self.assertIsNotNone(ev)
        self.assertEqual(ev.text, "确认 #T001")

        # Verify morning digest card + scheduler failure auto-diagnosis
        sched = MorningScheduler(self.cfg)
        self.cfg.schedules = [
            ScheduleJob(id="ok_job", bot_id="alpha", cron="0 9 * * *", cmd="echo all-good"),
            ScheduleJob(id="fail_job", bot_id="beta", cron="0 9 * * *", cmd="exit 1", on_failure="invoke_bot"),
        ]
        brain = MasterBrain(self.cfg)
        recs = sched.run_all(biz_date="2026-12-11", on_failure_diagnose=brain, dry_run=True)
        self.assertEqual(recs[0].status, "succeeded")
        self.assertEqual(recs[1].status, "failed")
        self.assertIn("Bot诊断:", recs[1].summary)

        digest = sched.format_morning_digest(recs)
        digest_card = build_morning_digest_card("2026-12-11", digest, has_failures=True)
        self.assertEqual(digest_card["header"]["template"], "red")

        # Dry-run send via FeishuBotPlatform
        bot_plat = FeishuBotPlatform(owner_chat_id="oc_owner_dm", dry_run=True)
        engine = HubEngine(self.cfg, bot_plat, dry_run=True)
        self.assertIn("未找到任务 #T001", engine.handle_event(ev))

        # Owner help command replies immediately without creating a #T001 task
        from core.types import IncomingEvent

        help_ev = IncomingEvent("feishu-bot", "oc_owner_dm", "p2p", "m_help", "Alex", "帮助")
        help_reply = engine.handle_event(help_ev)
        self.assertIn("主脑在线", help_reply)
        self.assertEqual(len(engine.state.list_tasks()), 0)

        # Owner natural chat ("你是谁") invokes isolated Master Brain AI and persists multi-turn history
        chat_ev = IncomingEvent("feishu-bot", "oc_owner_dm", "p2p", "m_who", "Alex", "你是谁")
        chat_reply = engine.handle_event(chat_ev)
        self.assertIn("CODEX_HOME=", chat_reply)
        self.assertEqual(len(engine.state.list_tasks()), 0)
        hist = engine.state.format_recent_history("oc_owner_dm")
        self.assertIn("你是谁", hist)

        # /new resets conversation history
        reset_ev = IncomingEvent("feishu-bot", "oc_owner_dm", "p2p", "m_reset", "Alex", "/new")
        reset_reply = engine.handle_event(reset_ev)
        self.assertIn("已开启新对话", reset_reply)
        self.assertEqual(engine.state.format_recent_history("oc_owner_dm"), "")

        # Owner direct prompt mentioning a project runs directly without #T001 confirmation friction
        direct_ev = IncomingEvent("feishu-bot", "oc_owner_dm", "p2p", "m_direct", "Alex", "帮我看下 alpha 数据")
        direct_reply = engine.handle_event(direct_ev)
        self.assertIn("alpha", direct_reply)
        self.assertEqual(len(engine.state.list_tasks()), 0)


if __name__ == "__main__":
    unittest.main()

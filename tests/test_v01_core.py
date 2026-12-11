"""End-to-end tests for agent-hub v0.1 core capabilities."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

import agents  # noqa: F401
import channels  # noqa: F401
from agents.codex import CodexAdapter
from config.loader import init_workspace, load_workspace, register_bot
from core.types import IncomingEvent, ScheduleJob
from hub.master import MasterBrain
from scheduler.runner import MorningScheduler


class TestAgentHubV01(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "ws"
        self.cfg = init_workspace(self.root, with_demo=True)
        pjson = self.root / "projects.json"
        data = json.loads(pjson.read_text(encoding="utf-8"))
        data["codex_homes_root"] = str(Path(self.tmp.name) / "codex_homes")
        pjson.write_text(json.dumps(data), encoding="utf-8")
        self.cfg = load_workspace(self.root)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_two_tier_memory_and_ask_master_pruning(self) -> None:
        p_alpha = Path(self.tmp.name) / "proj_alpha"
        p_beta = Path(self.tmp.name) / "proj_beta"
        p_alpha.mkdir()
        p_beta.mkdir()

        register_bot(self.root, "alpha", "Alpha Analytics", p_alpha, keywords=["alpha", "report"])
        register_bot(self.root, "beta", "Beta Billing", p_beta, keywords=["beta", "oauth"])

        cfg = load_workspace(self.root)
        brain = MasterBrain(cfg)

        brain.memory.append_bot_memory("beta", "OAuth 401 fix: verify APP_SECRET is not swapped with APP_ID.")
        idx_text = brain.memory.read_master_index()
        self.assertIn("beta (Beta Billing)", idx_text)
        self.assertIn("OAuth 401", idx_text)

        # Sub-bot `alpha` asks Master Brain about OAuth 401 -> gets pruned snippet from beta
        ans = brain.ask_master(from_bot="alpha", query="OAuth 401", max_chars=240)
        self.assertIn("bots/beta/MEMORY.md", ans.sources)
        self.assertIn("OAuth 401", ans.answer)

        # Sub-bot `alpha` asks about feishu verify -> hits CATALOG.md
        ans2 = brain.ask_master(from_bot="alpha", query="feishu verify")
        self.assertIn("CATALOG.md", ans2.sources)
        self.assertIn("verify_sheet", ans2.answer)

    def test_routing_bound_chat_and_dm_keywords(self) -> None:
        p_alpha = Path(self.tmp.name) / "proj_alpha"
        p_alpha.mkdir()
        register_bot(
            self.root,
            "alpha",
            "Alpha Analytics",
            p_alpha,
            keywords=["alpha", "metrics"],
            bound_chats=["oc_alpha_group"],
        )
        brain = MasterBrain(load_workspace(self.root))

        evt_group = IncomingEvent("feishu-user", "oc_alpha_group", "group", "m1", "colleague", "run report")
        spec, conf, reason = brain.route_event(evt_group)
        self.assertEqual(spec.id, "alpha")
        self.assertEqual(conf, 1.0)
        self.assertIn("bound_chat", reason)

        evt_dm = IncomingEvent("feishu-user", "oc_dm_1", "p2p", "m2", "colleague", "check alpha metrics")
        spec2, conf2, _ = brain.route_event(evt_dm)
        self.assertEqual(spec2.id, "alpha")
        self.assertGreaterEqual(conf2, 0.8)

    def test_codex_isolated_home_and_dry_run(self) -> None:
        fake_primary = Path(self.tmp.name) / "fake_primary_codex"
        fake_primary.mkdir()
        (fake_primary / "auth.json").write_text('{"token":"demo"}', encoding="utf-8")
        (fake_primary / "state_5.sqlite").write_text("DO_NOT_LINK", encoding="utf-8")

        iso_home = Path(self.tmp.name) / "iso_coco"
        adapter = CodexAdapter(primary_home=fake_primary)
        adapter.prepare_isolated_home(iso_home)

        self.assertTrue((iso_home / "auth.json").exists())
        self.assertFalse((iso_home / "state_5.sqlite").exists())
        self.assertTrue((iso_home / "config.toml").exists())

        brain = MasterBrain(load_workspace(self.root))
        res = brain.run_bot_task("demo", "test task", ephemeral=True, dry_run=True)
        self.assertTrue(res.ok)
        self.assertIn("--ephemeral", res.command)

    def test_scheduler_per_day_idempotency(self) -> None:
        cfg = load_workspace(self.root)
        sched = MorningScheduler(cfg)
        job = ScheduleJob(id="morning_ping", bot_id="demo", cron="0 9 * * *", cmd="echo ok-today")

        r1 = sched.run_job(job, biz_date="2026-12-11")
        self.assertEqual(r1.status, "succeeded")

        r2 = sched.run_job(job, biz_date="2026-12-11")
        self.assertEqual(r2.status, "skipped_already_done")

        digest = sched.format_morning_digest([r1, r2])
        self.assertIn("今日早间任务总览", digest)


if __name__ == "__main__":
    unittest.main()

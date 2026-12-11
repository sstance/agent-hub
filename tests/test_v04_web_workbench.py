"""End-to-end HTTP API tests for the Personal Assistant Desktop Workbench (`web/server.py`)."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path

import agents  # noqa: F401
import channels  # noqa: F401
from config.loader import init_workspace
from web.server import create_workbench_server


class TestWebWorkbench(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "ws"
        init_workspace(self.root, with_demo=False)
        pjson = self.root / "projects.json"
        data = json.loads(pjson.read_text(encoding="utf-8"))
        data["codex_homes_root"] = str(Path(self.tmp.name) / "isolated_homes")
        pjson.write_text(json.dumps(data), encoding="utf-8")

        self.server = create_workbench_server(self.root, host="127.0.0.1", port=0, dry_run=True)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def _req(self, path: str, body: dict | None = None):
        url = f"http://127.0.0.1:{self.port}{path}"
        if body is None:
            with urllib.request.urlopen(url, timeout=5) as resp:
                return resp.status, resp.read().decode("utf-8")
        req = urllib.request.Request(
            url,
            data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, resp.read().decode("utf-8")

    def test_workbench_ui_chat_harness_switch_and_memory(self) -> None:
        # 1. HTML UI renders
        st, html = self._req("/")
        self.assertEqual(st, 200)
        self.assertIn("Agent Hub", html)

        # 2. Create a new isolated project bot via API
        proj_dir = Path(self.tmp.name) / "proj_ops"
        proj_dir.mkdir()
        st, raw = self._req(
            "/api/bots",
            {"id": "ops", "name": "Ops Assistant", "project_dir": str(proj_dir), "harness": "codex", "keywords": "ops"},
        )
        self.assertEqual(st, 200)
        self.assertTrue(json.loads(raw)["ok"])

        # 3. Switch bot harness from codex -> claude while preserving memory
        st, raw = self._req("/api/bot/ops/harness", {"harness": "claude"})
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(raw)["harness"], "claude")

        # 4. Save SOUL.md & MEMORY.md and recall via FTS5
        st, raw = self._req(
            "/api/bot/ops/memory",
            {"soul": "Never deploy on Friday.", "memory": "# Memory\n- **上线规范**: 必须先跑 dry-run。"},
        )
        self.assertEqual(st, 200)
        st, sraw = self._req("/api/memory/search?q=dry-run")
        self.assertTrue(any("dry-run" in h["snippet"] for h in json.loads(sraw)["hits"]))

        # 5. Chat with Master Brain (dry-run) and verify history persistence
        st, craw = self._req("/api/bot/master/chat", {"message": "你好，介绍一下当前状态"})
        self.assertEqual(st, 200)
        self.assertTrue(json.loads(craw)["ok"])
        st, draw = self._req("/api/bot/master/details")
        self.assertEqual(len(json.loads(draw)["history"]), 2)


if __name__ == "__main__":
    unittest.main()

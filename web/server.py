"""Zero-dependency local HTTP + JSON API server powering the Agent Hub Personal Assistant Workbench.

Endpoints:
- GET  /                         : Serves the Orca / Grok Bot style dark 3-pane desktop UI
- GET  /api/state                : Workspace overview (bots, pending tasks, schedules, Feishu status)
- GET  /api/bot/<id>/details     : SOUL.md, MEMORY.md, topic files, and recent chat history
- POST /api/bot/<id>/chat        : Send a message to Master Brain or an isolated project bot (real AI)
- POST /api/bot/<id>/clear       : Reset conversation context (/new) for this bot chat
- POST /api/bot/<id>/memory      : Save SOUL.md / MEMORY.md and rebuild master/INDEX.md + FTS5
- POST /api/bot/<id>/upkeep      : Run Orca-style Memory Upkeep (CRUD distill + 200-line archive)
- POST /api/bots                 : Register a new isolated project bot
- POST /api/tasks/<id>/approve   : Approve and send task draft back to original Feishu group
- POST /api/tasks/<id>/reply     : Send custom edited reply back to original Feishu group
- POST /api/tasks/<id>/cancel    : Cancel a pending task
- GET  /api/memory/search?q=...  : SQLite FTS5 recall across all bots & topic archives
"""

from __future__ import annotations

import json
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Optional

from channels.feishu_user import FeishuUserPlatform
from config.loader import load_workspace, register_bot
from core.types import IncomingEvent
from hub.engine import HubEngine
from hub.master import MasterBrain
from hub.state import HubStateStore
from memory.store import MAX_MEMORY_LINES


STATIC_INDEX = Path(__file__).parent / "index.html"


def _chat_key_for_bot(bot_id: str, owner_chat_id: str) -> str:
    if bot_id == "master":
        return owner_chat_id or "web-master"
    return f"web-bot-{bot_id}"


def create_workbench_server(
    workspace: Path,
    host: str = "127.0.0.1",
    port: int = 8765,
    dry_run: bool = False,
) -> ThreadingHTTPServer:
    ws_root = workspace.expanduser().resolve()

    class WorkbenchHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            # Keep terminal logs concise
            pass

        def _send_json(self, payload: Any, status: int = 200) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _send_html(self, html_text: str) -> None:
            raw = html_text.encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _read_json_body(self) -> Dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length <= 0:
                return {}
            raw = self.rfile.read(length).decode("utf-8", errors="replace")
            try:
                data = json.loads(raw)
                return data if isinstance(data, dict) else {}
            except json.JSONDecodeError:
                return {}

        def _load_ctx(self):
            cfg = load_workspace(ws_root)
            brain = MasterBrain(cfg)
            state = HubStateStore(cfg.state_db_path)
            return cfg, brain, state

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)

            try:
                if path in {"/", "/index.html"}:
                    self._send_html(STATIC_INDEX.read_text(encoding="utf-8"))
                    return

                cfg, brain, state = self._load_ctx()

                if path == "/api/state":
                    tasks = state.list_tasks(limit=30)
                    bots_list = [
                        {
                            "id": b.id,
                            "name": b.name,
                            "project_dir": str(b.project_dir),
                            "harness": b.harness,
                            "keywords": b.keywords,
                            "bound_chats": b.bound_chats,
                            "description": b.description,
                        }
                        for b in sorted(cfg.bots.values(), key=lambda x: x.id)
                    ]
                    self._send_json(
                        {
                            "workspace": str(cfg.root),
                            "default_harness": cfg.default_harness,
                            "feishu": {
                                "owner_name": cfg.feishu.owner_name,
                                "owner_chat_id": cfg.feishu.owner_chat_id,
                                "poll_interval_sec": cfg.feishu.poll_interval_sec,
                                "watch_chats": cfg.feishu.watch_chats,
                            },
                            "bots": bots_list,
                            "tasks": [t.__dict__ for t in tasks],
                            "pending_count": sum(
                                1 for t in tasks if t.status in {"pending_confirm", "awaiting_delivery"}
                            ),
                            "schedules": [s.__dict__ for s in cfg.schedules],
                            "dry_run": dry_run,
                        }
                    )
                    return

                if path == "/api/memory/search":
                    q = (qs.get("q") or [""])[0].strip()
                    bot_filter = (qs.get("bot") or [""])[0].strip() or None
                    hits = brain.memory.search_fts(q, bot_id=bot_filter, limit=8) if q else []
                    self._send_json({"query": q, "hits": [h.__dict__ for h in hits]})
                    return

                if path.startswith("/api/bot/") and path.endswith("/details"):
                    bot_id = path[len("/api/bot/") : -len("/details")].strip("/")
                    if bot_id != "master" and bot_id not in cfg.bots:
                        self._send_json({"error": f"Unknown bot: {bot_id}"}, status=404)
                        return
                    soul = brain.memory.read_soul(bot_id)
                    mem = brain.memory.read_bot_memory(bot_id)
                    tdir = brain.memory.bot_topics_dir(bot_id)
                    topics = sorted(p.name for p in tdir.glob("*.md")) if tdir.exists() else []
                    chat_key = _chat_key_for_bot(bot_id, cfg.feishu.owner_chat_id)
                    history = [
                        {"role": r, "content": c, "created_at": ts}
                        for r, c, ts in state.get_recent_history(chat_key, limit=24)
                    ]
                    self._send_json(
                        {
                            "bot_id": bot_id,
                            "soul": soul,
                            "memory": mem,
                            "memory_lines": len(mem.splitlines()) if mem else 0,
                            "max_memory_lines": MAX_MEMORY_LINES,
                            "topics": topics,
                            "history": history,
                        }
                    )
                    return

                self._send_json({"error": "Not found"}, status=404)
            except Exception as exc:
                self._send_json({"error": str(exc)}, status=500)

        def do_POST(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            body = self._read_json_body()

            try:
                cfg, brain, state = self._load_ctx()

                if path == "/api/bots":
                    bot_id = str(body.get("id", "")).strip()
                    name = str(body.get("name", "")).strip()
                    project_dir = str(body.get("project_dir", "")).strip()
                    if not bot_id or not name or not project_dir:
                        self._send_json({"error": "id, name, and project_dir are required"}, status=400)
                        return
                    kws = [k.strip() for k in str(body.get("keywords", "")).split(",") if k.strip()]
                    chats = [c.strip() for c in str(body.get("bound_chats", "")).split(",") if c.strip()]
                    spec = register_bot(
                        root=ws_root,
                        bot_id=bot_id,
                        name=name,
                        project_dir=Path(project_dir),
                        harness=str(body.get("harness", cfg.default_harness) or cfg.default_harness),
                        keywords=kws,
                        bound_chats=chats,
                        description=str(body.get("description", "")).strip(),
                    )
                    MasterBrain(load_workspace(ws_root)).memory.rebuild_master_index()
                    self._send_json({"ok": True, "bot_id": spec.id})
                    return

                if path.startswith("/api/bot/"):
                    parts = path[len("/api/bot/") :].strip("/").split("/")
                    if len(parts) != 2:
                        self._send_json({"error": "Invalid bot endpoint"}, status=404)
                        return
                    bot_id, action = parts
                    if bot_id != "master" and bot_id not in cfg.bots:
                        self._send_json({"error": f"Unknown bot: {bot_id}"}, status=404)
                        return
                    chat_key = _chat_key_for_bot(bot_id, cfg.feishu.owner_chat_id)

                    if action == "chat":
                        msg = str(body.get("message", "")).strip()
                        if not msg:
                            self._send_json({"error": "Empty message"}, status=400)
                            return
                        history_text = state.format_recent_history(chat_key, limit=10)
                        state.append_chat_turn(chat_key, "user", msg)
                        if bot_id == "master":
                            res = brain.run_master_chat(msg, dry_run=dry_run, history_text=history_text)
                        else:
                            res = brain.run_bot_task(
                                bot_id, msg, ephemeral=True, dry_run=dry_run, history_text=history_text
                            )
                        reply_text = (res.stdout if res.ok else (res.stderr or res.stdout or f"exit={res.exit_code}")).strip()
                        state.append_chat_turn(chat_key, "assistant", reply_text[:2500])
                        self._send_json({"ok": res.ok, "reply": reply_text, "bot_id": bot_id})
                        return

                    if action == "clear":
                        cleared = state.clear_chat_history(chat_key)
                        self._send_json({"ok": True, "cleared": cleared})
                        return

                    if action == "memory":
                        if "soul" in body:
                            sp = brain.memory.bot_soul_path(bot_id)
                            sp.parent.mkdir(parents=True, exist_ok=True)
                            sp.write_text(str(body["soul"]), encoding="utf-8")
                        if "memory" in body:
                            mp = brain.memory.bot_memory_path(bot_id)
                            mp.parent.mkdir(parents=True, exist_ok=True)
                            mp.write_text(str(body["memory"]), encoding="utf-8")
                            brain.memory.archive_overflow(bot_id)
                        brain.memory.rebuild_master_index()
                        indexed = brain.memory.reindex_fts()
                        self._send_json({"ok": True, "fts_docs": indexed})
                        return

                    if action == "upkeep":
                        report = brain.run_memory_upkeep(bot_id=bot_id, chat_id=chat_key, dry_run=dry_run)
                        self._send_json({"ok": True, "report": report})
                        return

                    if action == "harness":
                        new_harness = str(body.get("harness", "")).strip()
                        if new_harness not in {"codex", "claude", "antigravity"}:
                            self._send_json({"error": f"Unsupported harness: {new_harness}"}, status=400)
                            return
                        pjson = ws_root / "projects.json"
                        raw_cfg = json.loads(pjson.read_text(encoding="utf-8"))
                        if bot_id == "master":
                            raw_cfg["default_harness"] = new_harness
                        else:
                            for b in raw_cfg.get("bots", []):
                                if b.get("id") == bot_id:
                                    b["harness"] = new_harness
                        pjson.write_text(json.dumps(raw_cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                        MasterBrain(load_workspace(ws_root)).memory.rebuild_master_index()
                        self._send_json({"ok": True, "bot_id": bot_id, "harness": new_harness})
                        return

                if path.startswith("/api/tasks/"):
                    parts = path[len("/api/tasks/") :].strip("/").split("/")
                    if len(parts) != 2:
                        self._send_json({"error": "Invalid task endpoint"}, status=404)
                        return
                    task_id, action = parts
                    plat = FeishuUserPlatform(
                        identity=cfg.feishu.identity,
                        owner_name=cfg.feishu.owner_name,
                        owner_chat_id=cfg.feishu.owner_chat_id,
                        watch_chats=cfg.feishu.watch_chats,
                        dry_run=dry_run,
                    )
                    engine = HubEngine(cfg, plat, dry_run=dry_run)
                    if action == "approve":
                        out = engine.approve_task(task_id)
                        self._send_json({"ok": True, "message": out})
                        return
                    if action == "reply":
                        text = str(body.get("text", "")).strip()
                        if not text:
                            self._send_json({"error": "Reply text required"}, status=400)
                            return
                        rec = state.get_task(task_id)
                        if not rec:
                            self._send_json({"error": f"Task {task_id} not found"}, status=404)
                            return
                        origin = IncomingEvent(
                            platform=rec.platform,
                            chat_id=rec.source_chat_id,
                            chat_type="group",
                            message_id=rec.source_message_id,
                            sender_name=rec.sender_name,
                            text=rec.raw_text,
                            thread_id=rec.thread_id,
                        )
                        plat.reply(origin, text)
                        state.update_task(task_id, status="delivered", draft_reply=text)
                        self._send_json({"ok": True, "message": f"Replied to {rec.source_chat_id}"})
                        return
                    if action == "cancel":
                        state.update_task(task_id, status="cancelled")
                        self._send_json({"ok": True, "message": f"Cancelled #{task_id}"})
                        return

                self._send_json({"error": "Not found"}, status=404)
            except Exception as exc:
                self._send_json({"error": str(exc)}, status=500)

    return ThreadingHTTPServer((host, port), WorkbenchHandler)


def serve_workbench(
    workspace: Path,
    host: str = "127.0.0.1",
    port: int = 8765,
    dry_run: bool = False,
) -> None:
    server = create_workbench_server(workspace, host=host, port=port, dry_run=dry_run)
    print(f"[agent-hub ui] Personal Assistant Workbench running at http://{host}:{port} (workspace={workspace})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()

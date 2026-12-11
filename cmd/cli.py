"""Unified CLI entrypoint for agent-hub."""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path
from typing import List, Optional

# Trigger auto-registration of built-in adapters
import agents  # noqa: F401
import channels  # noqa: F401

from channels.cli_repl import CliReplPlatform
from channels.feishu_bot import FeishuBotPlatform, build_morning_digest_card
from channels.feishu_user import FeishuUserPlatform
from config.loader import DEFAULT_WORKSPACE_DIR, init_workspace, load_workspace, register_bot
from core.registry import list_agents, list_platforms
from daemon.launchd import install_launchd, render_launchd_plist, uninstall_launchd
from hub.engine import HubEngine
from hub.master import MasterBrain
from hub.state import HubStateStore
from mcp.server import MasterMcpServer
from memory.store import MemoryStore
from scheduler.daily_recap import generate_daily_recap
from scheduler.runner import MorningScheduler
from web.server import serve_workbench


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="agent-hub",
        description="Hub-and-Spoke multi-project Bot orchestrator with isolated memories & zero-clutter Codex isolation.",
    )
    p.add_argument(
        "--workspace",
        type=Path,
        default=DEFAULT_WORKSPACE_DIR,
        help=f"Private workspace directory (default: {DEFAULT_WORKSPACE_DIR})",
    )
    sub = p.add_subparsers(dest="command", required=True)

    # init
    p_init = sub.add_parser("init", help="Initialize a private agent-hub workspace")
    p_init.add_argument("--no-demo", action="store_true", help="Skip creating starter demo bot")

    # bot
    p_bot = sub.add_parser("bot", help="Manage isolated project bots")
    bot_sub = p_bot.add_subparsers(dest="bot_cmd", required=True)
    bot_sub.add_parser("list", help="List registered project bots")
    p_badd = bot_sub.add_parser("add", help="Register a new isolated project bot")
    p_badd.add_argument("bot_id", help="Short bot ID (e.g. analytics, billing)")
    p_badd.add_argument("--name", required=True, help="Human-readable project name")
    p_badd.add_argument("--dir", required=True, type=Path, help="Project repository directory")
    p_badd.add_argument("--harness", default="codex", help="Agent harness (default: codex)")
    p_badd.add_argument("--keywords", default="", help="Comma-separated routing keywords")
    p_badd.add_argument("--chats", default="", help="Comma-separated bound Feishu chat IDs")
    p_badd.add_argument("--verify-cmd", default="", help="Verification/dry-run command")
    p_badd.add_argument("--desc", default="", help="Project scope summary")

    # memory
    p_mem = sub.add_parser("memory", help="Manage handoff-ready bot memories, FTS5 recall & upkeep")
    mem_sub = p_mem.add_subparsers(dest="mem_cmd", required=True)
    p_madd = mem_sub.add_parser("add", help="Append a learning to a specific bot's MEMORY.md")
    p_madd.add_argument("bot_id")
    p_madd.add_argument("note")
    p_madd.add_argument("--section", default="Domain Rules & Pitfalls")
    p_madd.add_argument("--commit", action="store_true", help="Auto git commit if workspace is a git repo")
    p_mup = mem_sub.add_parser("upsert", help="Overwrite or add a `**key**: value` fact in MEMORY.md")
    p_mup.add_argument("bot_id")
    p_mup.add_argument("key")
    p_mup.add_argument("value")
    p_mup.add_argument("--section", default="Current Facts & Mappings")
    p_msea = mem_sub.add_parser("search", help="Search all memories via SQLite FTS5")
    p_msea.add_argument("query")
    p_msea.add_argument("--bot", dest="bot_id", default=None)
    p_msea.add_argument("--limit", type=int, default=5)
    p_mkeep = mem_sub.add_parser("upkeep", help="Run Orca-style Memory Upkeep (distill, overwrite conflicts, cap 200 lines)")
    p_mkeep.add_argument("--bot", dest="bot_id", default="master")
    p_mkeep.add_argument("--dry-run", action="store_true")
    mem_sub.add_parser("rebuild-index", help="Rebuild master/INDEX.md and FTS5 recall index")
    mem_sub.add_parser("sync-codex", help="Incrementally sync new/updated primary ~/.codex sessions (read-only)")

    # ask-master
    p_ask = sub.add_parser("ask-master", help="Sub-bot Pull-on-Demand query to Master Brain")
    p_ask.add_argument("--from", dest="from_bot", required=True, help="Requesting sub-bot ID")
    p_ask.add_argument("--query", required=True, help="Focused question for Master Brain")
    p_ask.add_argument("--max-chars", type=int, default=800)
    p_ask.add_argument("--json", action="store_true", dest="as_json")

    # run
    p_run = sub.add_parser("run", help="Run a task inside a project bot's isolated harness home")
    p_run.add_argument("bot_id", help="Target project bot ID")
    p_run.add_argument("task", help="Task description")
    p_run.add_argument("--ephemeral", action="store_true", help="Run without saving session history")
    p_run.add_argument("--dry-run", action="store_true", help="Print isolated execution plan without invoking CLI")

    # serve (mobile Feishu real-time WebSocket, polling loop, or local REPL)
    p_serve = sub.add_parser("serve", help="Start Feishu real-time WebSocket (feishu-bot), polling (feishu-user), or local REPL")
    p_serve.add_argument("--platform", default="feishu-bot", choices=["feishu-bot", "feishu-user", "cli"])
    p_serve.add_argument("--once", action="store_true", help="Poll once and exit (feishu-user only)")
    p_serve.add_argument("--dry-run", action="store_true", help="Simulate Codex & Feishu sends without side effects")

    # tasks (unified ledger & mobile approval)
    p_tasks = sub.add_parser("tasks", help="Inspect or approve tasks in the unified task ledger")
    tasks_sub = p_tasks.add_subparsers(dest="tasks_cmd", required=True)
    tasks_sub.add_parser("list", help="List recent tasks")
    p_tapp = tasks_sub.add_parser("approve", help="Approve pending execution or delivery for a task ID")
    p_tapp.add_argument("task_id", help="Task ID such as T001")
    p_tapp.add_argument("--dry-run", action="store_true")

    # daemon
    p_daemon = sub.add_parser("daemon", help="Manage macOS launchd background hosting")
    d_sub = p_daemon.add_subparsers(dest="daemon_cmd", required=True)
    p_dren = d_sub.add_parser("render", help="Print launchd plist with caffeinate keep-awake")
    p_dren.add_argument("--label", default="io.agent-hub.daemon")
    p_dren.add_argument("--no-keep-awake", action="store_true")
    p_dins = d_sub.add_parser("install", help="Sync code to workspace/app and load macOS LaunchAgents")
    p_dins.add_argument("--no-ui", action="store_true", help="Skip installing the web workbench LaunchAgent")
    p_dins.add_argument("--ui-port", type=int, default=8765)
    p_dins.add_argument("--no-keep-awake", action="store_true")
    d_sub.add_parser("uninstall", help="Unload and remove agent-hub macOS LaunchAgents")

    # mcp (v0.3 native Stdio MCP server)
    p_mcp = sub.add_parser("mcp", help="Run native Stdio MCP server exposing ask_master / list_bots / record_memory")
    mcp_sub = p_mcp.add_subparsers(dest="mcp_cmd", required=True)
    mcp_sub.add_parser("serve", help="Start JSON-RPC 2.0 MCP server over stdio")

    # schedule (v0.3 Script-First morning scheduler & digest push)
    p_sched = sub.add_parser("schedule", help="Run scheduled jobs with per-day idempotency and morning digest")
    sched_sub = p_sched.add_subparsers(dest="sched_cmd", required=True)
    p_srun = sched_sub.add_parser("run", help="Run all enabled scheduled jobs for a business date")
    p_srun.add_argument("--date", dest="biz_date", default=None, help="Business date (YYYY-MM-DD)")
    p_srun.add_argument("--force", action="store_true", help="Ignore per-day idempotency and re-run")
    p_srun.add_argument("--notify", action="store_true", help="Push morning digest card to owner on Feishu")
    p_srun.add_argument("--dry-run", action="store_true", help="Dry-run failure diagnostics and Feishu push")

    # recap (next-morning visual daily work recap card & Markdown archive)
    p_recap = sub.add_parser("recap", help="Generate & optionally push a visual Feishu daily work recap card")
    p_recap.add_argument("--date", dest="target_date", default=None, help="Target date YYYY-MM-DD (default: yesterday)")
    p_recap.add_argument("--send", action="store_true", help="Push the visual recap card to owner_chat_id on Feishu")
    p_recap.add_argument("--dry-run", action="store_true", help="Simulate LLM distillation and Feishu push")

    # ui (Personal Assistant Desktop Workbench)
    p_ui = sub.add_parser("ui", help="Launch the local Personal Assistant Desktop Workbench (web UI)")
    p_ui.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    p_ui.add_argument("--port", type=int, default=8765, help="Bind port (default: 8765)")
    p_ui.add_argument("--dry-run", action="store_true", help="Dry-run model & Feishu calls")

    # doctor
    sub.add_parser("doctor", help="Inspect installed CLI harnesses, platforms, and workspace status")

    return p


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    ws: Path = args.workspace

    if args.command == "init":
        cfg = init_workspace(ws, with_demo=not args.no_demo)
        MemoryStore(cfg).rebuild_master_index()
        print(f"Initialized agent-hub workspace at: {cfg.root}")
        print(f"Registered bots: {', '.join(cfg.bots.keys()) or '(none)'}")
        return 0

    if args.command == "doctor":
        print("Registered agent adapters:", ", ".join(list_agents()))
        print("Registered platform adapters:", ", ".join(list_platforms()))
        for binary in ("codex", "agy", "claude", "lark-cli"):
            print(f"  {binary}: {shutil.which(binary) or 'not found'}")
        try:
            ws_status = "initialized" if (ws / "projects.json").exists() else "not initialized"
        except OSError:
            ws_status = "inaccessible (permission denied)"
        print(f"Workspace ({ws}): {ws_status}")
        return 0

    if args.command == "daemon":
        if args.daemon_cmd == "render":
            plist = render_launchd_plist(
                label=args.label,
                python_bin=sys.executable,
                workspace=ws.expanduser().resolve(),
                keep_awake=not args.no_keep_awake,
            )
            print(plist)
            return 0
        if args.daemon_cmd == "install":
            repo_dir = Path(__file__).resolve().parent.parent
            lines = install_launchd(
                repo_dir=repo_dir,
                workspace=ws.expanduser().resolve(),
                python_bin=sys.executable,
                with_ui=not args.no_ui,
                ui_port=args.ui_port,
                keep_awake=not args.no_keep_awake,
            )
            for line in lines:
                print(line)
            return 0
        if args.daemon_cmd == "uninstall":
            for line in uninstall_launchd():
                print(line)
            return 0

    if args.command == "bot":
        if args.bot_cmd == "list":
            cfg = load_workspace(ws)
            for b in cfg.bots.values():
                print(f"- {b.id} ({b.name}) | harness={b.harness} | dir={b.project_dir}")
            return 0
        if args.bot_cmd == "add":
            kws = [k.strip() for k in args.keywords.split(",") if k.strip()]
            chats = [c.strip() for c in args.chats.split(",") if c.strip()]
            spec = register_bot(
                root=ws,
                bot_id=args.bot_id,
                name=args.name,
                project_dir=args.dir,
                harness=args.harness,
                keywords=kws,
                bound_chats=chats,
                verify_cmd=args.verify_cmd,
                description=args.desc,
            )
            MemoryStore(load_workspace(ws)).rebuild_master_index()
            print(f"Added bot '{spec.id}' -> {spec.project_dir} (harness={spec.harness})")
            return 0

    cfg = load_workspace(ws)
    brain = MasterBrain(cfg)

    if args.command == "memory":
        if args.mem_cmd == "add":
            p = brain.memory.append_bot_memory(args.bot_id, args.note, section=args.section, auto_git_commit=args.commit)
            print(f"Updated {p} and rebuilt {cfg.master_index_path}")
            return 0
        if args.mem_cmd == "upsert":
            p, act = brain.memory.upsert_fact(args.bot_id, args.key, args.value, section=args.section)
            print(f"{act} '{args.key}' in {p} and refreshed FTS5 index")
            return 0
        if args.mem_cmd == "search":
            hits = brain.memory.search_fts(args.query, bot_id=args.bot_id, limit=args.limit)
            if not hits:
                print("(no memory hits)")
                return 0
            for h in hits:
                print(f"[{h.source}]\n{h.snippet}\n")
            return 0
        if args.mem_cmd == "upkeep":
            report = brain.run_memory_upkeep(bot_id=args.bot_id, dry_run=args.dry_run)
            print(json.dumps(report, ensure_ascii=False, indent=2))
            return 0
        if args.mem_cmd == "rebuild-index":
            idx = brain.memory.rebuild_master_index()
            n_docs = brain.memory.reindex_fts()
            print(f"Rebuilt {idx} and FTS5 index ({n_docs} sections)")
            return 0
        if args.mem_cmd == "sync-codex":
            from memory.codex_sync import sync_codex_sessions

            res = sync_codex_sessions(cfg)
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

    if args.command == "ask-master":
        ans = brain.ask_master(args.from_bot, args.query, max_chars=args.max_chars)
        if args.as_json:
            print(json.dumps(ans.__dict__, ensure_ascii=False, indent=2))
        else:
            print(ans.answer)
        return 0

    if args.command == "run":
        res = brain.run_bot_task(args.bot_id, args.task, ephemeral=args.ephemeral, dry_run=args.dry_run)
        if res.stdout:
            print(res.stdout)
        if res.stderr:
            print(res.stderr, file=sys.stderr)
        return res.exit_code

    if args.command == "tasks":
        state = HubStateStore(cfg.state_db_path)
        if args.tasks_cmd == "list":
            rows = state.list_tasks()
            if not rows:
                print("(no tasks)")
                return 0
            for t in rows:
                print(f"#{t.task_id} [{t.status}] bot={t.bot_id} src={t.source_chat_id} :: {t.raw_text[:60]}")
            return 0
        if args.tasks_cmd == "approve":
            plat = FeishuUserPlatform(
                identity=cfg.feishu.identity,
                owner_name=cfg.feishu.owner_name,
                owner_chat_id=cfg.feishu.owner_chat_id,
                watch_chats=cfg.feishu.watch_chats,
                dry_run=args.dry_run,
            )
            engine = HubEngine(cfg, plat, dry_run=args.dry_run)
            print(engine.approve_task(args.task_id))
            return 0

    if args.command == "recap":
        res = generate_daily_recap(cfg, target_date=args.target_date, create_doc=True, dry_run=args.dry_run)
        print(f"Archived daily recap -> {res['archive_path']}")
        if res.get("doc_url"):
            print(f"Created Feishu Cloud Doc -> {res['doc_url']}")
        print("\n" + res["summary"])
        if args.send:
            bot_plat = FeishuBotPlatform(owner_chat_id=cfg.feishu.owner_chat_id, dry_run=args.dry_run)
            bot_plat.send_card(cfg.feishu.owner_chat_id, res["card"])
            print(f"\nSent recap card to {cfg.feishu.owner_chat_id or '(dry-run)'}")
        return 0

    if args.command == "ui":
        serve_workbench(ws, host=args.host, port=args.port, dry_run=args.dry_run)
        return 0

    if args.command == "mcp" and args.mcp_cmd == "serve":
        MasterMcpServer(cfg).serve_stdio()
        return 0

    if args.command == "schedule" and args.sched_cmd == "run":
        sched = MorningScheduler(cfg)
        records = sched.run_all(
            biz_date=args.biz_date,
            force=args.force,
            on_failure_diagnose=brain,
            dry_run=args.dry_run,
        )
        digest = sched.format_morning_digest(records)
        print(digest)
        if args.notify:
            has_failures = any(r.status == "failed" for r in records)
            date_label = args.biz_date or (records[0].biz_date if records else "today")
            bot_plat = FeishuBotPlatform(owner_chat_id=cfg.feishu.owner_chat_id, dry_run=args.dry_run)
            card = build_morning_digest_card(date_label, digest, has_failures=has_failures)
            bot_plat.send_card(cfg.feishu.owner_chat_id, card)
        return 0

    if args.command == "serve":
        if args.platform == "cli":
            plat = CliReplPlatform()
            engine = HubEngine(cfg, plat, dry_run=args.dry_run)
            plat.start(lambda ev: engine.handle_event(ev) or "(ignored noise)")
            return 0
        if args.platform == "feishu-bot":
            plat = FeishuBotPlatform(
                owner_chat_id=cfg.feishu.owner_chat_id,
                owner_name=cfg.feishu.owner_name,
                app_id=cfg.feishu.app_id,
                app_secret=cfg.feishu.app_secret,
                dry_run=args.dry_run,
            )
            engine = HubEngine(cfg, plat, dry_run=args.dry_run)
            plat.start(engine.dispatch_event, once=args.once)
            return 0
        # Auto-merge explicit watch_chats + all bots' bound_chats so adding a project bot auto-watches its group
        merged_chats = list(dict.fromkeys(
            list(cfg.feishu.watch_chats)
            + [cid for b in cfg.bots.values() for cid in b.bound_chats]
        ))
        plat = FeishuUserPlatform(
            identity=cfg.feishu.identity,
            owner_name=cfg.feishu.owner_name,
            owner_chat_id=cfg.feishu.owner_chat_id,
            watch_chats=merged_chats,
            open_chats=cfg.feishu.open_chats,
            bot_name=cfg.feishu.bot_name,
            poll_interval_sec=cfg.feishu.poll_interval_sec,
            dry_run=args.dry_run,
            media_dir=cfg.root / "media",
        )
        engine = HubEngine(cfg, plat, dry_run=args.dry_run, auto_diagnose_group=True)
        plat.start(
            engine.dispatch_event,
            once=args.once,
            on_bot_chats=engine.sync_discovered_bot_chats,
            on_tick=engine.maybe_sync_codex,
        )
        return 0

    return 0


if __name__ == "__main__":
    raise SystemExit(main())

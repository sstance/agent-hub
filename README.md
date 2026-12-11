# agent-hub

**English** · [简体中文](./README.zh-CN.md)

> **Hub-and-Spoke multi-project Bot orchestrator** — Run all your projects from your phone (Feishu/Lark) with **1 Master Brain + N isolated Project Bots**, **Pull-on-Demand `ask-master` context pruning**, **two-tier Markdown memory**, **Script-First morning scheduling**, and **zero clutter in your primary Codex sidebar**.

---

## Why `agent-hub`?

Most IM-to-Coding-Agent bridges map `1 chat = 1 folder` or spam new conversations into your primary `~/.codex` sidebar. Once you juggle 10+ projects, 20+ group chats, and daily colleague DMs, context bleeds across projects and your agent history becomes unusable.

`agent-hub` solves this with four core principles:

1. **Hub-and-Spoke Least-Privilege Isolation**: Each project has its own isolated bot (`bots/<id>/`) that only sees its own repository and `MEMORY.md`.
2. **Pull-on-Demand `ask-master`**: When a project bot needs a cross-project reusable capability or historical pitfall, it calls `agent-hub ask-master --from <id> --query "..."`. Master Brain searches global `CATALOG.md` + all sub-bot memories and returns **only the pruned snippet (≤800 chars)** needed.
3. **Zero Main-Codex Clutter (`CODEX_HOME` Isolation)**: Every bot runs in its own isolated `CODEX_HOME` (symlinking only `auth.json` & `skills`, never touching your primary `~/.codex` sessions) and supports `--ephemeral` for read-only/one-shot runs.
4. **Script-First Morning Scheduler**: Recurring morning jobs run deterministic scripts first (zero tokens, per-day SQLite idempotency) and only invoke the isolated bot on failure, rolling up one concise morning digest.

---

## Directory Layout (inspired by `cc-connect`)

```text
agent-hub/
├── .github/workflows/  # Automated CI tests
├── agents/             # Harness adapters (`codex` isolated CODEX_HOME, `claude` CLAUDE_CONFIG_DIR, `antigravity`)
├── channels/           # IM adapters (`feishu-user` via lark-cli, `feishu-bot` interactive cards, `cli` REPL)
├── cmd/                # Unified CLI entrypoint (`init`, `bot`, `memory`, `ask-master`, `run`, `serve`, `mcp`, `schedule`, `doctor`)
├── config/             # Workspace initializer & `projects.json` loader
├── core/               # Abstract interfaces & plugin registries (ZERO reverse imports)
├── daemon/             # macOS `launchd` keep-awake plist generator
├── docs/               # Architecture & setup documentation
├── examples/           # Anonymized starter workspace templates
├── hub/                # Master Brain routing, `ask-master` pruning, SQLite task ledger & approval engine
├── mcp/                # Zero-dependency native Stdio MCP server (`ask_master`, `list_bots`, `record_memory`)
├── memory/             # Two-tier Markdown memory (`bots/*/MEMORY.md` -> auto-derived `master/INDEX.md`)
├── scheduler/          # Script-First morning scheduler, per-day idempotency, failure diagnosis & morning digest
├── skills/             # Agent Skills (`ask-master/SKILL.md`)
└── tests/              # Automated unit tests
```

---

## Quick Start (Python 3.9+, zero external dependencies)

```bash
# 1. Check installed harnesses (codex / agy / lark-cli)
python3 -m cmd.cli doctor

# 2. Initialize your private workspace (separated from this OSS repo)
python3 -m cmd.cli init --workspace ~/.agent-hub

# 3. Register an isolated project bot
python3 -m cmd.cli bot add analytics \
  --name "Analytics Pipeline" \
  --dir ~/projects/analytics \
  --harness codex \
  --keywords "analytics,report,metrics"

# 4. Record a project-specific memory (auto-updates master/INDEX.md)
python3 -m cmd.cli memory add analytics "Daily metrics always use T-1 UTC+8 cutoff"

# 5. Test Pull-on-Demand `ask-master` from a sub-bot
python3 -m cmd.cli ask-master --from analytics --query "feishu verify"

# 6. Dry-run an isolated Codex execution (zero impact on ~/.codex)
python3 -m cmd.cli run analytics "Check today's report pipeline" --ephemeral --dry-run

# 7. Start native Stdio MCP server (for Codex / Claude Code sub-bots)
python3 -m cmd.cli --workspace ~/.agent-hub mcp serve

# 8. Run morning jobs (per-day idempotent) and push digest card
python3 -m cmd.cli --workspace ~/.agent-hub schedule run --notify --dry-run
```

---

## Roadmap

- **v0.1 (Done)**: Core Hub-and-Spoke engine, two-tier Markdown memory, `ask-master` pruning, isolated `CODEX_HOME` adapter, Script-First idempotent scheduler, CLI & tests.
- **v0.2 (Done)**: Mobile-first `feishu-user` (`lark-cli` v1.0+ compatible) polling loop, noise filter, 15s burst coalescing, SQLite task ledger, 2-step mobile approval commands (`确认 #T001` / `切换 #T001 <bot>` / `取消 #T001` / `状态`), and `daemon render` keep-awake plist.
- **v0.3 (Done)**: Official `feishu-bot` interactive approval/digest cards & callback parser, zero-dependency native Stdio MCP server (`ask_master` / `list_bots` / `record_memory`), Claude Code adapter (`CLAUDE_CONFIG_DIR` isolation), and `schedule run --notify` morning digest push.

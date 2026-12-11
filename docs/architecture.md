# Architecture · Hub-and-Spoke Agent Hub

`agent-hub` separates **framework code** (this public repository) from your **private workspace** (`~/.agent-hub` or your own private Git repo).

## Core Principles

1. **Master Brain × Isolated Project Bots**: Each project owns its own `bots/<id>/BOT.md`, `MEMORY.md`, and `schedules.json`. Sub-bots never read sibling bots directly.
2. **Two-Tier Markdown Memory**:
   - Tier 1 (`master/INDEX.md`): Auto-derived 5–8 line summary per bot, always loaded by Master Brain.
   - Tier 2 (`bots/<id>/MEMORY.md`): Read on demand by Master Brain when answering `ask-master`.
3. **Zero Main-Codex Clutter**: `agents/codex.py` creates an isolated `CODEX_HOME` per bot, symlinking only `auth.json` and `skills` while isolating `sessions/` and `state_*.sqlite`.
4. **Script-First Morning Scheduler**: Runs deterministic scripts with per-day SQLite idempotency first; invokes the isolated bot only on failure and rolls up one morning digest.

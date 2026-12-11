"""Workspace configuration loader & initializer.

Uses JSON (`projects.json`) in stdlib-only v0.1 so `agent-hub` runs with zero external dependencies.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

from core.types import BotSpec, ScheduleJob


DEFAULT_WORKSPACE_DIR = Path.home() / ".agent-hub"

WORKSPACE_GITIGNORE = """# Secrets & local runtime state (NEVER commit)
.env
.env.*
!.env.example
*.private.*
state.db
*.sqlite*
.codex-homes/
.locks/
logs/
"""


@dataclass
class FeishuConfig:
    owner_name: str = ""
    owner_chat_id: str = ""
    bot_name: str = ""
    identity: str = "user"  # "user" (lark-cli personal) | "bot"
    poll_interval_sec: int = 30
    watch_chats: List[str] = field(default_factory=list)
    open_chats: List[str] = field(default_factory=list)
    app_id: str = ""
    app_secret: str = ""


@dataclass
class WorkspaceConfig:
    root: Path
    default_harness: str = "codex"
    codex_homes_root: Path = field(default_factory=lambda: Path.home() / ".codex-agent-hub")
    feishu: FeishuConfig = field(default_factory=FeishuConfig)
    bots: Dict[str, BotSpec] = field(default_factory=dict)
    schedules: List[ScheduleJob] = field(default_factory=list)

    @property
    def catalog_path(self) -> Path:
        return self.root / "CATALOG.md"

    @property
    def master_dir(self) -> Path:
        return self.root / "master"

    @property
    def master_index_path(self) -> Path:
        return self.master_dir / "INDEX.md"

    @property
    def bots_dir(self) -> Path:
        return self.root / "bots"

    @property
    def state_db_path(self) -> Path:
        return self.root / "state.db"


def init_workspace(root: Path, with_demo: bool = True) -> WorkspaceConfig:
    """Initialize a clean private user workspace separated from the OSS codebase."""
    root = root.expanduser().resolve()
    (root / "master").mkdir(parents=True, exist_ok=True)
    (root / "bots").mkdir(parents=True, exist_ok=True)
    (root / ".locks").mkdir(parents=True, exist_ok=True)

    gitignore = root / ".gitignore"
    if not gitignore.exists():
        gitignore.write_text(WORKSPACE_GITIGNORE, encoding="utf-8")

    catalog = root / "CATALOG.md"
    if not catalog.exists():
        catalog.write_text(
            "# Shared Capabilities Catalog\n\n"
            "Cross-project reusable modules known to Master Brain.\n\n"
            "## feishu.verify_after_write\n"
            "- **Keywords**: feishu, sheet, verify, readback, 飞书, 写表校验\n"
            "- **Entry**: `verify_sheet(before, after, updates)`\n"
            "- **Usage**: Always compare written target cells against expected values and assert no unintended edits.\n",
            encoding="utf-8",
        )

    master_mem = root / "master" / "MEMORY.md"
    if not master_mem.exists():
        master_mem.write_text(
            "# Master Brain Memory\n\n"
            "- Never pollute the user's primary `~/.codex` session history.\n"
            "- When a sub-bot calls `ask-master`, return only the minimal pruned snippet needed.\n"
            "- Never auto-send unapproved messages to external group chats.\n",
            encoding="utf-8",
        )

    projects_json = root / "projects.json"
    if not projects_json.exists():
        initial_data = {
            "default_harness": "codex",
            "codex_homes_root": str(Path.home() / ".codex-agent-hub"),
            "feishu": {
                "owner_name": "",
                "owner_chat_id": "",
                "identity": "user",
                "poll_interval_sec": 30,
                "watch_chats": [],
            },
            "bots": [],
        }
        if with_demo:
            demo_dir = root / "demo-project"
            demo_dir.mkdir(exist_ok=True)
            initial_data["bots"].append(
                {
                    "id": "demo",
                    "name": "Demo Project Bot",
                    "project_dir": str(demo_dir),
                    "harness": "codex",
                    "keywords": ["demo", "sample", "示例"],
                    "bound_chats": [],
                    "verify_cmd": "echo demo-ok",
                    "description": "Starter bot for testing Master Brain <-> Sub-Bot memory and ask-master.",
                }
            )
            _seed_bot_files(root, "demo", "Demo Project Bot", demo_dir, "Starter demo project.")
        projects_json.write_text(json.dumps(initial_data, ensure_ascii=False, indent=2), encoding="utf-8")

    return load_workspace(root)


def _seed_bot_files(root: Path, bot_id: str, name: str, project_dir: Path, description: str) -> None:
    bot_dir = root / "bots" / bot_id
    (bot_dir / "journal").mkdir(parents=True, exist_ok=True)

    bot_md = bot_dir / "BOT.md"
    if not bot_md.exists():
        bot_md.write_text(
            f"# {name} (`{bot_id}`)\n\n"
            f"- **Project Dir**: `{project_dir}`\n"
            f"- **Scope**: {description or 'Only handle tasks belonging to this project.'}\n"
            f"- **Cross-project help**: If you need a shared capability outside this repo, call `agent-hub ask-master --from {bot_id} --query \"...\"`.\n",
            encoding="utf-8",
        )

    mem_md = bot_dir / "MEMORY.md"
    if not mem_md.exists():
        mem_md.write_text(
            f"# Memory · {bot_id}\n\n"
            "## Summary\n"
            f"- Project `{name}` initialized at `{project_dir}`.\n\n"
            "## Domain Rules & Pitfalls\n"
            "- (Record confirmed business rules and fixed bugs here.)\n\n"
            "## Reusable Outputs\n"
            "- (List reusable functions produced in this project.)\n",
            encoding="utf-8",
        )

    sched_json = bot_dir / "schedules.json"
    if not sched_json.exists():
        sched_json.write_text(json.dumps({"jobs": []}, ensure_ascii=False, indent=2), encoding="utf-8")


def register_bot(
    root: Path,
    bot_id: str,
    name: str,
    project_dir: Path,
    harness: str = "codex",
    keywords: Optional[List[str]] = None,
    bound_chats: Optional[List[str]] = None,
    verify_cmd: str = "",
    description: str = "",
) -> BotSpec:
    """Add or update an isolated project bot in `projects.json` and scaffold its memory folder."""
    root = root.expanduser().resolve()
    projects_json = root / "projects.json"
    if not projects_json.exists():
        init_workspace(root, with_demo=False)

    data = json.loads(projects_json.read_text(encoding="utf-8"))
    bots_list = [b for b in data.get("bots", []) if b.get("id") != bot_id]
    entry = {
        "id": bot_id,
        "name": name,
        "project_dir": str(project_dir.expanduser().resolve()),
        "harness": harness,
        "keywords": keywords or [bot_id, name],
        "bound_chats": bound_chats or [],
        "verify_cmd": verify_cmd,
        "description": description,
    }
    bots_list.append(entry)
    data["bots"] = bots_list
    projects_json.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    _seed_bot_files(root, bot_id, name, project_dir.expanduser().resolve(), description)

    return BotSpec(
        id=bot_id,
        name=name,
        project_dir=project_dir.expanduser().resolve(),
        harness=harness,
        keywords=entry["keywords"],
        bound_chats=entry["bound_chats"],
        verify_cmd=verify_cmd,
        description=description,
    )


def load_workspace(root: Path) -> WorkspaceConfig:
    """Load `projects.json` and all per-bot `schedules.json` files."""
    root = root.expanduser().resolve()
    projects_json = root / "projects.json"
    if not projects_json.exists():
        raise FileNotFoundError(
            f"Workspace not initialized at {root}. Run `agent-hub init --workspace {root}` first."
        )

    data = json.loads(projects_json.read_text(encoding="utf-8"))
    fraw = data.get("feishu") or {}
    cfg = WorkspaceConfig(
        root=root,
        default_harness=data.get("default_harness", "codex"),
        codex_homes_root=Path(
            data.get("codex_homes_root", str(Path.home() / ".codex-agent-hub"))
        ).expanduser(),
        feishu=FeishuConfig(
            owner_name=fraw.get("owner_name", ""),
            owner_chat_id=fraw.get("owner_chat_id", ""),
            bot_name=fraw.get("bot_name", ""),
            identity=fraw.get("identity", "user"),
            poll_interval_sec=int(fraw.get("poll_interval_sec", 30)),
            watch_chats=list(fraw.get("watch_chats", [])),
            open_chats=list(fraw.get("open_chats", [])),
            app_id=fraw.get("app_id", ""),
            app_secret=fraw.get("app_secret", ""),
        ),
    )

    for raw in data.get("bots", []):
        spec = BotSpec(
            id=raw["id"],
            name=raw.get("name", raw["id"]),
            project_dir=Path(raw["project_dir"]).expanduser().resolve(),
            harness=raw.get("harness", cfg.default_harness),
            keywords=list(raw.get("keywords", [])),
            bound_chats=list(raw.get("bound_chats", [])),
            verify_cmd=raw.get("verify_cmd", ""),
            description=raw.get("description", ""),
        )
        cfg.bots[spec.id] = spec

        sched_file = root / "bots" / spec.id / "schedules.json"
        if sched_file.exists():
            sdata = json.loads(sched_file.read_text(encoding="utf-8"))
            for j in sdata.get("jobs", []):
                cfg.schedules.append(
                    ScheduleJob(
                        id=j["id"],
                        bot_id=spec.id,
                        cron=j["cron"],
                        cmd=j["cmd"],
                        mode=j.get("mode", "script_first"),
                        on_failure=j.get("on_failure", "invoke_bot"),
                        depends_on=list(j.get("depends_on", [])),
                        description=j.get("description", ""),
                    )
                )

    return cfg

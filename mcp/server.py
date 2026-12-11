"""Native Stdio MCP Server (JSON-RPC 2.0) exposing Master Brain tools to Codex & Claude Code.

Zero external dependencies (Python 3.9+ stdlib). Supports both newline-delimited JSON-RPC
and LSP-style `Content-Length` framing over stdio.

Tools exposed:
- `ask_master`: Pull-on-Demand pruned query across CATALOG.md and all bots/*/MEMORY.md.
- `list_bots`: List registered isolated project bots and their scopes.
- `record_memory`: Append a reusable learning to a bot's MEMORY.md and rebuild master/INDEX.md.
"""

from __future__ import annotations

import json
import sys
from typing import Any, Dict, IO, List, Optional

from config.loader import WorkspaceConfig
from hub.master import MasterBrain


PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO = {"name": "agent-hub-master", "version": "0.3.0"}

TOOL_DEFINITIONS: List[Dict[str, Any]] = [
    {
        "name": "ask_master",
        "description": (
            "Pull-on-Demand query to Master Brain. Searches global CATALOG.md and sibling bots' "
            "MEMORY.md and returns only the minimal pruned snippet (<=800 chars) needed."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "from_bot": {"type": "string", "description": "Requesting project bot ID"},
                "query": {"type": "string", "description": "Focused question or capability keyword"},
                "max_chars": {"type": "integer", "default": 800, "description": "Max response characters"},
            },
            "required": ["from_bot", "query"],
        },
    },
    {
        "name": "list_bots",
        "description": "List all registered isolated project bots, their harnesses, and project directories.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "record_memory",
        "description": "Append a project-specific learning or pitfall fix to a bot's MEMORY.md and rebuild master/INDEX.md.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "bot_id": {"type": "string", "description": "Target project bot ID (or 'master')"},
                "note": {"type": "string", "description": "Concise learning or pitfall fix to record"},
                "section": {"type": "string", "default": "Domain Rules & Pitfalls"},
            },
            "required": ["bot_id", "note"],
        },
    },
    {
        "name": "upsert_memory",
        "description": "Mem0-style CRUD upsert: overwrite an existing `**key**: ...` fact in MEMORY.md (or add if new) to prevent conflicting stale facts.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "bot_id": {"type": "string", "description": "Target bot ID (or 'master')"},
                "key": {"type": "string", "description": "Short unique fact key (e.g. '测试群映射')"},
                "value": {"type": "string", "description": "Current authoritative value"},
                "section": {"type": "string", "default": "Current Facts & Mappings"},
            },
            "required": ["bot_id", "key", "value"],
        },
    },
    {
        "name": "search_memory",
        "description": "On-demand SQLite FTS5 recall across MEMORY.md, memory/*.md topic archives, and CATALOG.md.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search keywords or phrase"},
                "bot_id": {"type": "string", "description": "Optional bot ID filter"},
                "limit": {"type": "integer", "default": 5},
            },
            "required": ["query"],
        },
    },
]


class MasterMcpServer:
    """Stateless JSON-RPC 2.0 MCP server backed by MasterBrain."""

    def __init__(self, cfg: WorkspaceConfig) -> None:
        self.cfg = cfg
        self.brain = MasterBrain(cfg)

    def handle_request(self, req: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Handle one JSON-RPC request dict. Returns None for notifications without an id."""
        method = req.get("method", "")
        req_id = req.get("id")
        params = req.get("params") or {}

        # Notifications (no id) require no response
        if req_id is None and method.startswith("notifications/"):
            return None

        if method == "initialize":
            return self._ok(
                req_id,
                {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {"tools": {}},
                    "serverInfo": SERVER_INFO,
                },
            )

        if method == "ping":
            return self._ok(req_id, {})

        if method == "tools/list":
            return self._ok(req_id, {"tools": TOOL_DEFINITIONS})

        if method == "tools/call":
            return self._handle_tool_call(req_id, params)

        if req_id is None:
            return None
        return self._err(req_id, -32601, f"Method not found: {method}")

    def _handle_tool_call(self, req_id: Any, params: Dict[str, Any]) -> Dict[str, Any]:
        name = params.get("name", "")
        args = params.get("arguments") or {}

        try:
            if name == "ask_master":
                from_bot = str(args.get("from_bot", "")).strip()
                query = str(args.get("query", "")).strip()
                max_chars = int(args.get("max_chars", 800))
                if not from_bot or not query:
                    return self._tool_error(req_id, "Both 'from_bot' and 'query' are required.")
                ans = self.brain.ask_master(from_bot=from_bot, query=query, max_chars=max_chars)
                payload = json.dumps(ans.__dict__, ensure_ascii=False, indent=2)
                return self._ok(req_id, {"content": [{"type": "text", "text": payload}], "isError": False})

            if name == "list_bots":
                bots = [
                    {
                        "id": b.id,
                        "name": b.name,
                        "harness": b.harness,
                        "project_dir": str(b.project_dir),
                        "keywords": b.keywords,
                    }
                    for b in self.cfg.bots.values()
                ]
                return self._ok(
                    req_id,
                    {"content": [{"type": "text", "text": json.dumps(bots, ensure_ascii=False, indent=2)}], "isError": False},
                )

            if name == "record_memory":
                bot_id = str(args.get("bot_id", "")).strip()
                note = str(args.get("note", "")).strip()
                section = str(args.get("section", "Domain Rules & Pitfalls")).strip()
                if bot_id != "master" and bot_id not in self.cfg.bots:
                    return self._tool_error(req_id, f"Unknown bot_id: {bot_id}")
                path = self.brain.memory.append_bot_memory(bot_id, note, section=section)
                return self._ok(
                    req_id,
                    {
                        "content": [{"type": "text", "text": f"Recorded memory in {path} and rebuilt master/INDEX.md."}],
                        "isError": False,
                    },
                )

            if name == "upsert_memory":
                bot_id = str(args.get("bot_id", "")).strip()
                key = str(args.get("key", "")).strip()
                value = str(args.get("value", "")).strip()
                section = str(args.get("section", "Current Facts & Mappings")).strip()
                if bot_id != "master" and bot_id not in self.cfg.bots:
                    return self._tool_error(req_id, f"Unknown bot_id: {bot_id}")
                path, action = self.brain.memory.upsert_fact(bot_id, key, value, section=section)
                return self._ok(
                    req_id,
                    {
                        "content": [{"type": "text", "text": f"{action} fact '{key}' in {path}."}],
                        "isError": False,
                    },
                )

            if name == "search_memory":
                query = str(args.get("query", "")).strip()
                bot_id = str(args.get("bot_id", "")).strip() or None
                limit = int(args.get("limit", 5))
                hits = self.brain.memory.search_fts(query, bot_id=bot_id, limit=limit)
                payload = json.dumps([h.__dict__ for h in hits], ensure_ascii=False, indent=2)
                return self._ok(req_id, {"content": [{"type": "text", "text": payload}], "isError": False})

            return self._tool_error(req_id, f"Unknown tool: {name}")
        except Exception as exc:
            return self._tool_error(req_id, str(exc))

    def _ok(self, req_id: Any, result: Dict[str, Any]) -> Dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    def _err(self, req_id: Any, code: int, message: str) -> Dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}

    def _tool_error(self, req_id: Any, message: str) -> Dict[str, Any]:
        return self._ok(req_id, {"content": [{"type": "text", "text": message}], "isError": True})

    def serve_stdio(self, stdin: Optional[IO[str]] = None, stdout: Optional[IO[str]] = None) -> None:
        """Serve JSON-RPC requests over stdio (supports both NDJSON and Content-Length framing)."""
        inp = stdin or sys.stdin
        out = stdout or sys.stdout

        while True:
            line = inp.readline()
            if not line:
                break
            stripped = line.strip()
            if not stripped:
                continue

            use_content_length = False
            if stripped.lower().startswith("content-length:"):
                use_content_length = True
                length = int(stripped.split(":", 1)[1].strip())
                # Consume remaining headers until blank line
                while True:
                    hdr = inp.readline()
                    if not hdr or hdr.strip() == "":
                        break
                raw_body = inp.read(length)
            else:
                raw_body = stripped

            try:
                req = json.loads(raw_body)
            except json.JSONDecodeError:
                continue

            resp = self.handle_request(req)
            if resp is None:
                continue

            encoded = json.dumps(resp, ensure_ascii=False)
            if use_content_length:
                byte_len = len(encoded.encode("utf-8"))
                out.write(f"Content-Length: {byte_len}\r\n\r\n{encoded}")
            else:
                out.write(encoded + "\n")
            out.flush()

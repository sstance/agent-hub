"""Zero-dependency native Stdio MCP server exposing `ask_master` to isolated sub-bots."""

from .server import MasterMcpServer

__all__ = ["MasterMcpServer"]

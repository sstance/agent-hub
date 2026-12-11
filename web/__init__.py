"""Local desktop-grade Web Workbench (Orca / Grok Bot style) for agent-hub."""

from .server import create_workbench_server, serve_workbench

__all__ = ["create_workbench_server", "serve_workbench"]

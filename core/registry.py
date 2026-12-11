"""Plugin registries for Agent and Platform adapters."""

from __future__ import annotations

from typing import Callable, Dict, List

from .types import AgentAdapter, PlatformAdapter

AgentFactory = Callable[[], AgentAdapter]
PlatformFactory = Callable[[], PlatformAdapter]

_AGENT_REGISTRY: Dict[str, AgentFactory] = {}
_PLATFORM_REGISTRY: Dict[str, PlatformFactory] = {}


def register_agent(name: str, factory: AgentFactory) -> None:
    _AGENT_REGISTRY[name.lower()] = factory


def create_agent(name: str) -> AgentAdapter:
    key = name.lower()
    if key not in _AGENT_REGISTRY:
        available = ", ".join(sorted(_AGENT_REGISTRY.keys())) or "(none)"
        raise KeyError(f"Unknown agent harness '{name}'. Registered: {available}")
    return _AGENT_REGISTRY[key]()


def list_agents() -> List[str]:
    return sorted(_AGENT_REGISTRY.keys())


def register_platform(name: str, factory: PlatformFactory) -> None:
    _PLATFORM_REGISTRY[name.lower()] = factory


def create_platform(name: str) -> PlatformAdapter:
    key = name.lower()
    if key not in _PLATFORM_REGISTRY:
        available = ", ".join(sorted(_PLATFORM_REGISTRY.keys())) or "(none)"
        raise KeyError(f"Unknown platform '{name}'. Registered: {available}")
    return _PLATFORM_REGISTRY[key]()


def list_platforms() -> List[str]:
    return sorted(_PLATFORM_REGISTRY.keys())

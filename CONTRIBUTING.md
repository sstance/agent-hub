# Contributing to agent-hub

We welcome contributions — especially new **channel adapters** (`channels/`), **agent harness adapters** (`agents/`), and **skills** (`skills/`).

## Architecture Rule

`core/` defines abstract interfaces and registries and **must never import** from `agents/`, `channels/`, `hub/`, `memory/`, or `scheduler/`.

## Local Development

```bash
python3 -m unittest discover -s tests -v
python3 -m cmd.cli doctor
```

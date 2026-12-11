---
name: ask-master
description: Pull-on-Demand query tool for isolated project bots to request pruned cross-project capabilities or historical fixes from Master Brain.
---

# ask-master

When working inside an isolated project bot and you need a shared capability, API pattern, or pitfall fix from another project, run:

```bash
python3 -m cmd.cli ask-master --from <your-bot-id> --query "<focused question>"
```

Master Brain searches global `CATALOG.md` and `bots/*/MEMORY.md`, and returns **only the minimal pruned snippet (<=800 chars)** you asked for.

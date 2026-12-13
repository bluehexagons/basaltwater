---
name: basaltwater-agent-tasks
description: Schedule or recover independent Basaltwater tasks, bounded goals and receipts.
metadata:
  managed-by: basaltwater
---

# Tasks and goals

Use one scheduler. Follow session rules for [T3 thread work](../basaltwater-subagents/references/t3-scheduling.md).
Independent tasks have separate permissions, workspaces and receipts. They
inherit no T3 tools or tabs.

- Check task MCP capabilities and recent runs, or use
  `basaltw agent tasks capabilities --json` and
  `basaltw agent tasks list --history-limit 5 --json`. Confirm worker health.
- [Create or change work](references/scheduling.md) · [Examples](references/recipes.md).
  Bound follow-ups. Indefinite recurrence needs explicit authority.
- [Run and report](../basaltwater-agent-operations/references/unattended-tasks.md).
  Keep secrets out. Retain task and run IDs. Check receipts and reconcile
  effects before retrying. Cancellation leaves changes in place.

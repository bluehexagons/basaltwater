---
name: basaltwater-agent-tasks
description: Schedule, inspect or recover independent Basaltwater tasks, bounded Codex goals and execution receipts.
metadata:
  managed-by: basaltwater
---

# Tasks and goals

Choose one owner. Follow active session rules for work tied to a T3 thread,
including watches and [native schedules](../basaltwater-subagents/references/t3-scheduling.md).
Independent Basaltwater tasks have their own workspace, limits, permissions
and receipts. They inherit no T3 thread tools or browser state.

- **Inspect** with the available task MCP tools or
  `basaltw agent tasks capabilities --json` and
  `basaltw agent tasks list --history-limit 5 --json`. Check worker readiness.
- **Schedule or change** authorized work using [task controls](references/scheduling.md).
  Choose finite attempts or a deadline for a follow-up. Indefinite recurrence
  needs authorization for that cadence. See [example requests](references/recipes.md).
- **Run or report** using [unattended guidance](../basaltwater-agent-operations/references/unattended-tasks.md).
  Keep findings and evidence paths in the checkpoint. Use the report's
  `environment_feedback` for difficulties and `follow_up` for operator review.

Preserve the task and run IDs. Read the receipt before declaring success or
retrying. Cancellation leaves edits and external requests in place. Keep
credentials out of prompts, checkpoints and events.

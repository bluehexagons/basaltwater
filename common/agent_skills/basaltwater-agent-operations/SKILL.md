---
name: basaltwater-agent-operations
description: Check Debian agent readiness, update tools, manage credentials and holds, request privileges or diagnose unattended runs.
metadata:
  managed-by: basaltwater
---

# Agent operations

For discovery outside Git use `basaltw agent context`. In a checkout select a
scope, such as `basaltw agent manifest . --capability development --json`.
For an operation, read the matching procedure.

| Task | Reference |
| --- | --- |
| Check the host or update terminal agents | [Readiness and updates](references/readiness.md) |
| Find project tools, terminal settings or rendering checks | [Project tools](references/project-tools.md) |
| Protect active work across a restart window | [Shared maintenance holds](references/maintenance.md) |
| Add software or request an approved root action | [Software](references/privilege.md#request-tools) · [Command broker](references/privilege.md#request-a-command) |
| Check credentials, log in or rotate secrets | [Protected input](references/credentials.md) |
| Run a saved prompt or report an environment issue | [Unattended runs](references/unattended-tasks.md) · [Local feedback](references/unattended-tasks.md#account-local-operator-feedback) |
| Create or control an independent job | [Tasks and goals](../basaltwater-agent-tasks/SKILL.md) |

Keep changes within the user's authority and session permissions. Preserve
other tasks' holds. Use protected input for credentials and keep them out of
logs and source control.

For [context budgets](https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/agent-context.md)
check the active session's effective window and compaction target. Keep the
managed budget unless the user requests or approves a larger one. Carry that
scope across compaction and restore temporary changes when it ends.

---
name: basaltwater-agent-operations
description: Check Debian readiness, updates, holds, credentials, privilege or unattended runs.
metadata:
  managed-by: basaltwater
---

# Debian agent operations

Outside Git use `basaltw agent context` (includes compute limits and serial vs
parallel guidance). Check `basaltw agent resources --json` before heavy builds
or parallel tests. In a checkout scope discovery, for example
`basaltw agent manifest . --capability development --json`.

- [Readiness and updates](references/readiness.md) · [Project tools](references/project-tools.md)
  · [Shared holds](references/maintenance.md)
- [Software](references/privilege.md#request-tools) · [Command approval](references/privilege.md#request-a-command)
  · [Stored secrets](references/secrets.md) · [Logins](references/credentials.md)
- [Schedule or inspect](../basaltwater-agent-tasks/SKILL.md) · [Unattended runs](references/unattended-tasks.md)
  · [Feedback](references/unattended-tasks.md#account-local-operator-feedback)

Respect authority and other tasks' holds. Keep credentials out of logs and Git.
Respect configured [context preferences](https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/agent-context.md).
Carry the scope of temporary overrides across compaction and restore them afterward.

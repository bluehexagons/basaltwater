---
name: basaltwater-t3code
description: Diagnose, pair, update or recover a managed Debian T3 Code service.
metadata:
  managed-by: basaltwater
---

# Debian T3 Code

Start with `basaltw agent doctor --capability t3code --json` and failed
checks for the user's `t3code.service`. Use VM triage for host pressure.
Keep logs and credentials private. Use platform guidance for CachyOS or Windows.

- [Logs](references/service.md) · [Pairing](references/service.md#pairing-and-browser-sessions)
  · [Git](references/service.md#server-side-git) · [Providers and sharing](references/operations.md)
- [Claude Code](references/operations.md#claude-code-through-t3) · [OpenCode](references/operations.md#opencode-through-t3) · [Antigravity](references/operations.md#antigravity-through-t3). For stale guidance,
  check the winning skill path and verify a fresh tool result before restarting anything.
- [Updates and recovery](references/updates.md). Basaltwater v2 requires fresh
  or Orchestrator V2 data. [Migrate V1](https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/t3-service.md#orchestration-v2-thread-migration)
  on a pre-v2 installation first.
- [Provider and skills](../basaltwater-project-development/references/t3-workflows.md#establish-the-execution-environment)
  · [Preview host](../basaltwater-project-development/references/collaborative-preview.md)

Check the completion receipt and unit before retrying. Restarting interrupts
active sessions. For one thread's guidance reload use **Restart agent session**
after the turn. Follow live schemas and session instructions.

---
name: basaltwater-agent-workspace
description: Manage worktrees, project notes and shared todos on a Debian agent VM.
metadata:
  managed-by: basaltwater
---

# Debian workspaces

Check the active checkout and owner before choosing a workflow.

- **T3** binds worktrees at launch and owns their cleanup. Follow the active
  session and [T3 worktree rules](../basaltwater-subagents/references/t3-orchestration.md#workspace-ownership-and-retention).
- **Basaltwater** provides a [managed worktree lifecycle](../basaltwater-subagents/references/lifecycle.md)
  for independent edits. Check the returned absolute path and preserve unrelated
  changes. A write to Git metadata may need access beyond the task sandbox.
- **Recurring jobs** can [provision their own worktree](https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/agent-task-ownership.md#choose-context-and-workspace-persistence).
  Check what the job already owns. Review pending edits between runs. Panel
  serialization leaves other sessions free to edit the same files.
- **Shared decisions and todos** use [account-local project memory](../basaltwater-project-development/references/project-memory.md).
  Start with a bounded index. Recheck current state before acting on a note.

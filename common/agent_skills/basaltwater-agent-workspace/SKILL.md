---
name: basaltwater-agent-workspace
description: Choose Debian worktrees, project notes and shared todos, or restore lost files from a backup.
metadata:
  managed-by: basaltwater
---

# Debian workspaces

Check the checkout, owner and pending changes. Follow its lifecycle.

- [T3](../basaltwater-subagents/references/t3-orchestration.md#workspace-ownership-and-retention)
  binds worktrees at launch and owns cleanup.
- [Recurring tasks](https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/agent-task-ownership.md#choose-context-and-workspace-persistence)
  can reuse edits. Check the checkpoint and other writers.
- [Independent worktrees](../basaltwater-subagents/references/lifecycle.md)
  need the returned absolute path and access to Git metadata.
- [Project memory](../basaltwater-project-development/references/project-memory.md)
  shares decisions and todos. Read the index first. Verify notes against live state.
- [Backups](https://github.com/bluehexagons/basaltwater/blob/main/docs/storage/backups.md#restore-files)
  can return a deleted or overwritten file without `sudo`. Start with
  `basaltw agent backups list PATH`.

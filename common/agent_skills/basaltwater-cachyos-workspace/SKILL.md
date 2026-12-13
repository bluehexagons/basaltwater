---
name: basaltwater-cachyos-workspace
description: Use Git worktrees, project notes and todos in a CachyOS account.
metadata:
  managed-by: basaltwater
---

# CachyOS workspaces

Find the actual checkout (`~/repos` unless configured otherwise). Setup
clones missing repos. Preserve existing branches and changes.

- [Independent worktrees](../basaltwater-subagents/references/lifecycle.md) work
  from fish. Coordinate ports, caches and the shared KDE session.
- [T3](../basaltwater-subagents/references/t3-orchestration.md#workspace-ownership-and-retention)
  owns its worktrees through cleanup.
- [Project memory](../basaltwater-project-development/references/project-memory.md)
  shares notes and todos. Check live state. Store secret references only.

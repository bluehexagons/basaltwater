---
name: basaltwater-cachyos-workspace
description: Manage worktrees, project notes and shared todos in the existing CachyOS account.
metadata:
  managed-by: basaltwater
---

# CachyOS workspaces

Locate the human user's actual checkout. Setup defaults to `~/repos` unless
`--agent-workspace` selects another root. It clones missing repositories and
leaves existing ones in place. Preserve local changes and the current branch.

- For concurrent edits outside T3, use the [managed worktree lifecycle](../basaltwater-subagents/references/lifecycle.md).
  The commands work from fish. Coordinate ports, caches and access to the
  single KDE session separately.
- For a bound T3 checkout, use [T3 worktree controls](../basaltwater-subagents/references/t3-orchestration.md#workspace-ownership-and-retention)
  from creation through cleanup.
- For shared notes, todos and secret-file references, use
  [project memory](../basaltwater-project-development/references/project-memory.md).
  Read selected records and verify current state. Keep credentials out of notes.

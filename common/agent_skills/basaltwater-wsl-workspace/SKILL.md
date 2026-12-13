---
name: basaltwater-wsl-workspace
description: Use Ubuntu WSL checkouts, Linux project memory and providers from Windows or T3.
metadata:
  managed-by: basaltwater
---

# Ubuntu WSL

Confirm distro, non-root user and checkout. Keep Git, dependencies and outputs
on Linux (`~/repos`). Use Windows for native builds. Tools, credentials and
skills belong to the selected account.

- Missing distro — [check Windows policy](../basaltwater-project-development/references/t3-platforms.md#windows-policy-and-ubuntu-wsl)
  with the administrator. Preserve policy. This profile adds no T3 service.
- Missing tools — check the [connection](../basaltwater-project-development/references/t3-workflows.md#establish-the-execution-environment)
  and `basaltw agent manifest . --capability skills --json` in Ubuntu.
  Rerun Windows setup from updated pinned source for authorized skill refresh.
  Update the T3 client separately. Verify a terminal and provider turn.
- [T3 worktrees](../basaltwater-subagents/references/t3-orchestration.md#workspace-ownership-and-retention)
  · [Independent worktrees](../basaltwater-subagents/references/lifecycle.md)
  · [Linux notes](../basaltwater-project-development/references/project-memory.md)
  · [Electron](../basaltwater-project-development/references/electron-testing.md#ubuntu-wsl-and-wslg)

Use only exposed tools. Sleep, logout, reboot or refresh can interrupt jobs
even with login keepalive.

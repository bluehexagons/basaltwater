---
name: basaltwater-wsl-workspace
description: Use Ubuntu WSL worktrees, project memory and Linux provider tools from Windows or T3.
metadata:
  managed-by: basaltwater
---

# Ubuntu WSL coding

Confirm the distribution, non-root Linux user and repository. Keep Git,
dependencies and Linux outputs on its filesystem, usually under `~/repos`.
Use the native Windows connection for Windows builds and tests.

| Task | Route |
| --- | --- |
| Independent Linux worktree | [Create, adopt, merge and clean up](../basaltwater-subagents/references/lifecycle.md) |
| T3-owned worktree | [T3 binding and retention](../basaltwater-subagents/references/t3-orchestration.md#workspace-ownership-and-retention) |
| Shared notes, todos or secret-file references | [Linux project memory](../basaltwater-project-development/references/project-memory.md) |
| Linux Electron tests | [Xvfb or WSLg](../basaltwater-project-development/references/electron-testing.md#ubuntu-wsl-and-wslg) |
| Missing distribution | [Windows managed policy](../basaltwater-project-development/references/t3-platforms.md#windows-policy-and-ubuntu-wsl) can disable WSL connections. Preserve policy and seek administrator review. |
| Wrong skills, commands or login | [Check the provider environment](../basaltwater-project-development/references/t3-workflows.md#establish-the-execution-environment). The Windows account has separate tools, settings and credentials. |

Check Linux guidance with `basaltw agent manifest . --capability skills --json`.
Rerun Windows setup from updated pinned source for an authorized Ubuntu skill
refresh. Update the Windows T3 client separately. Verify the intended connection
with a terminal and provider turn when authorized.

This profile supplies no T3 systemd service, Debian VM maintenance, panel,
gateway, XRDP or managed browser. Use only tools exposed in the session.
Avoid shutdown or refresh during active work. Sleep, logout or reboot can
interrupt jobs even with login keepalive.

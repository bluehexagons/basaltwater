---
name: basaltwater-cachyos-t3code
description: Operate T3 desktop, its alternative managed web service and T3 Connect on CachyOS.
metadata:
  managed-by: basaltwater
---

# CachyOS T3 Code

Run `basaltw local cachyos-doctor --json` as the desktop user. Check
`selected` on `package.t3code-bin` and `service.t3code` for the saved
desktop and web choices. A package can remain installed after a mode switch.
If neither is selected, verify the actual connection and service before acting.

| Mode | Procedure |
| --- | --- |
| Packaged `t3code-bin`, default `~/.t3` | [AUR updates, login startup and reload](references/desktop.md) |
| `basaltwater-cachyos-t3.service`, separate data under `~/.local/share/basaltwater/cachyos-t3/data` | [Pairing, Connect and activation recovery](references/web-service.md) |

Desktop mode disables the web service. Use desktop **Sharing & access** for
desktop pairing. Keep the two histories and credentials separate. For an
authorized switch to web, quit the desktop to free the port and select
`--web-interface t3code`. To switch back select `--t3code-desktop`. Use
[`refresh` for saved selections](../basaltwater-cachyos-workstation/references/setup-and-diagnosis.md#install-and-refresh-tools).
Omitting both flags on a full setup leaves the existing installation in place
but drops the mode from future refreshes. Successful web activation removes
managed desktop autostart.

Save work before the final interruption. Package review and sudo prompts stay
attached during setup. Inspect the detached completion worker and journal
afterward. A deferred `configuration.t3-completion` means activation is
pending or was interrupted. Desktop startup may wait for KDE login. Verify a terminal and an
authorized provider turn on the intended connection before claiming readiness.

Use [environment checks](../basaltwater-project-development/references/t3-workflows.md#establish-the-execution-environment)
for missing tools or skills, the installed preview skill for browser tasks and
[KDE SnapShots](references/desktop.md#kde-snapshots) for the capture helper.
Follow the active T3 instructions for thread work and scheduling.

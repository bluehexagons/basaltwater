---
name: basaltwater-cachyos-t3code
description: Operate CachyOS T3 desktop, the managed web service or T3 Connect.
metadata:
  managed-by: basaltwater
---

# CachyOS T3

Run `basaltw local cachyos-doctor --json` as the desktop user. Check
`selected` on `package.t3code-bin` and `service.t3code`. An installed package
can outlast its selection. Confirm the active connection and keep histories
and credentials separate.

Compare current activity (`service.t3code`) with login policy
(`startup.t3code-web`). Web mode requires both. Desktop mode expects the
web unit stopped and disabled or absent. An upstream `t3code.service` blocks
setup even when stopped. Use its original installer for any authorized change.

- [Packaged desktop](references/desktop.md) — `t3code-bin`, `~/.t3`,
  **Sharing & access** and [KDE SnapShots](references/desktop.md#kde-snapshots).
- [Managed web](references/web-service.md) — `basaltwater-cachyos-t3.service`
  with `~/.local/share/basaltwater/cachyos-t3/data`.

Use [refresh](../basaltwater-cachyos-workstation/references/setup-and-diagnosis.md#install-and-refresh-tools)
to retain the saved mode. A full setup without mode flags drops the saved
selection but leaves the installation in place. For an approved switch,
quit desktop before `--web-interface t3code`. Successful web activation
removes managed desktop autostart. `--t3code-desktop` disables the web service.

Save work before the final interruption. For deferred `configuration.t3-completion`
check the detached completion unit and journal. Desktop startup may await KDE
login. Verify a terminal and authorized provider turn on the
[target connection](../basaltwater-project-development/references/t3-workflows.md#establish-the-execution-environment).
Follow session rules for thread work.

---
name: basaltwater-cachyos-t3code
description: Operate CachyOS T3 desktop, the managed web service or T3 Connect.
metadata:
  managed-by: basaltwater
---

# CachyOS T3

Check `basaltw local cachyos-doctor --attention --json` as the desktop user.
Keep mode, history and credentials separate.

- [Packaged desktop](references/desktop.md) — `t3code-bin`, `~/.t3`,
  **Sharing & access** and [KDE SnapShots](references/desktop.md#kde-snapshots).
- [Managed web](references/web-service.md) — `basaltwater-cachyos-t3.service`
  with `~/.local/share/basaltwater/cachyos-t3/data`.

Omit mode flags to retain the selection. For an approved switch, quit desktop
before `--web-interface t3code`. Web activation removes managed desktop
autostart. `--t3code-desktop` disables the service.

Save work before final interruption. Check the detached completion unit and
journal. Desktop startup may await KDE login. Verify a terminal and authorized
provider turn on the [target connection](../basaltwater-project-development/references/t3-workflows.md#establish-the-execution-environment).
Follow session rules for thread work.

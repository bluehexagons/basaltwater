# T3 desktop setup and updates

`basaltw setup agent_cachyos localhost --t3code-desktop --codex` installs missing
`t3code-bin` through the Shelly CLI when installed
(`shelly install aur t3code-bin`). For installed packages, setup/refresh checks
`shelly list-updates aur --json` and runs `shelly update aur t3code-bin` only
when an update is available; it does not rebuild current packages. Only when
Shelly is absent does setup try paru, then yay. Fresh installs using CachyOS
Package Installer may need a [terminal AUR helper](https://github.com/bluehexagons/basaltwater/blob/main/docs/workstations/cachyos-install.md#prepare-an-aur-helper).
Preserve package-review prompts
and Shelly's configured AUR policy; do not switch helpers to bypass a failure.
Every desktop setup requires a helper. Failed queries, failed updates, and
updates leaving the installed version unchanged stop setup before startup
changes. `cachy-update` may skip AUR checks with only Shelly installed; use
`shelly list-updates aur` for routine checks. Install selected skills before
refreshing T3. Only after all steps, saved state and notifications finish does
desktop setup/refresh queue a detached user worker. This keeps local and remote
T3 terminals available for package-review and sudo prompts until completion.
The worker disables the managed web service, then gracefully sends SIGTERM to a running same-user `t3code-bin`,
waits for the app and its packaged child processes (including the embedded
server) to exit, and runs the package launcher with the app's profile/launch flags.
Consumed `t3code:` links are omitted, matching upstream relaunch behavior, so
refresh does not replay pairing or create another thread from a startup link.
The worker captures stable child process handles before shutdown so it still
waits if the backend outlives its parent. One 60-second deadline covers the
whole shutdown; a timeout leaves relaunch unapplied and reports the failure in
the worker journal. It never deletes the T3 home ownership lock. This prevents
an immediate reopen from failing with **This T3 home is unavailable** while
the previous backend is still releasing the data directory.
Readable app environment settings override the worker's inherited KDE user-manager
environment. Electron can clear `/proc` environment data; the fallback retains
display, runtime and session-bus settings rather than reopening without a display.
Missing graphical environment stops refresh before closing the app. The worker
coalesces overlapping requests using a private, process-bound timestamp receipt
at `/run/user/UID/basaltwater-t3-desktop-reopened.json` (0600). Matching both PID
and kernel start time prevents a stale receipt from suppressing refresh after
PID reuse; the receipt survives Electron clearing its exposed environment and
is discarded with the user runtime directory. Corrupt or unsafe receipts stop
discovery before shutdown and require local inspection. If writing a receipt
fails after shutdown, the worker warns and still relaunches the app; overlapping
requests may then reload it again.
The worker never force-kills. If the app was stopped, the worker starts
it using the systemd user manager's graphical environment when KDE's graphical
session is active; otherwise its journal explicitly defers launch until KDE login.
KDE login autostart remains enabled. The worker reloads provider configuration
and skills while preserving `~/.t3` data and credentials. Queue acceptance does
not prove readiness; on failure inspect the printed unit with
`journalctl --user -u UNIT`, then verify an authenticated provider turn and
terminal. Saved threads continue on the next message; automatic continuation
of interrupted turns follows T3's existing **Continue threads after server
update** setting, and queued turns still need user Resume.
The completion worker disables the Basaltwater web service;
an inactive service is expected in this mode. Setup retains all application data.
The `desktop-mode` marker under `~/.local/share/basaltwater/cachyos-t3` records
the selection. Do not launch another backend to repair a working desktop.

Desktop setup enables KDE login startup through the managed
`~/.config/autostart/t3code.desktop` entry (or absolute `$XDG_CONFIG_HOME`).
Matching the packaged desktop ID prevents a duplicate launch by Plasma session
restore. Desktop setup and refresh migrate the older
`basaltwater-cachyos-t3.desktop` entry. The entry uses `/usr/bin/t3code` and
skips an absent executable.
Normal quit leaves it stopped for this session. KDE's Autostart settings can
disable it; desktop setup/refresh re-enables it. Custom entries and symlinks at
the managed destination are refused before changes.

The doctor checks startup configuration without launching Electron. Setup and
the doctor both verify that `/usr/bin/t3code` and `/opt/t3code-bin/t3code`
are executable and owned by `t3code-bin`. If `package.t3code-bin` passes but
`tool.t3code` fails, inspect the reported file with `pacman -Qo` and check the
package with `pacman -Qk t3code-bin` before retrying setup.

Use the app's provider settings, local provider login, and an absolute path as
the provider's **Command** if KDE's PATH differs from the shell. Verify a thread and terminal
in the app. Use desktop Settings → Sharing & access (Connections in older
clients) for pairing or T3 Connect when
supported by that version. The [web CLI commands](web-service.md) configure a
separate environment from the desktop's default `~/.t3` data.
Turning on T3 Connect also opens a [direct listener](../../basaltwater-project-development/references/t3-platforms.md#desktop-app-network-and-tray)
that the workstation firewall limits. Refresh works with **Keep running in tray**.

## KDE SnapShots

On KDE Plasma 6 Wayland, the owner can enable **Settings → SnapShots** and
install T3's bundled per-user capture helper, then choose a key chord. No
sign-out is needed. X11 sessions are unsupported. This helper is separate from
Basaltwater's desktop-control portal helper and is not enabled by setup.

After a desktop package update, revisit capture setup if T3 reports an outdated
helper and choose **Update helper**. Updating `t3code-bin` alone does not replace
that per-user copy. For a shortcut that does not fire, inspect T3 Code under
**System Settings → Keyboard → Shortcuts**; try a letter chord if Shift plus a
number fails on the current layout. Remove the helper through **Manage capture
→ Access → Advanced**. Verify an actual capture after setup or a helper update;
package presence does not qualify capture or shortcut behavior.

See the [SnapShots setup guide](https://github.com/pingdotgg/t3code/blob/v0.1.15/docs/user/snap-shot.md#linux-wayland-desktops).

# Inspect and maintain the profile

[Documentation index](cachyos.md)

## Package and repository behavior

- Setup and refresh run `sudo pacman -Syu --noconfirm` using the enabled
  repositories before installing missing packages with `pacman -S --needed`.
  If `pacman -Syu` fails with a recognized mirror signature or network error,
  setup verifies alternate mirrors already listed in `/etc/pacman.conf` and its
  `Include` mirrorlists and retries once via a temporary
  `pacman --config <tmp> -Syyu` without modifying `/etc/pacman.conf` or
  `/etc/pacman.d/*`. If no healthy fallback mirror is available—or if
  `pacman -Syu` fails due to an upstream dependency conflict or pacman lock—setup
  logs recovery guidance, defers the system upgrade, and continues updating
  independent components as long as all required repository and AUR packages
  are already installed. The package check includes UFW for managed firewall
  rules. AUR builds and T3 desktop updates wait for a successful full upgrade.
  See [refresh and recovery](cachyos-refresh.md#upgrade-and-repeat-your-last-setup).
  Run the same mirror check and fallback upgrade separately with
  `basaltw local cachyos-update` or `python3 scripts/cachyos_update.py` from a
  raw checkout. Pacman honors configured package exclusions. Setup checks the
  installed package inventory after installation and reports any requested
  package that was skipped. AUR updates follow the selected tool's own workflow.
  `--dry-run` includes the upgrade in the plan.
- Package upgrades, installation and pruning old pacman downloads may prompt
  for sudo.
  Agent CLIs, the T3 web runtime, user-cache cleanup, and repository checks are
  otherwise noninteractive. Setup installs no update or cleanup timers.
  [Weekly cleanup](#optional-weekly-cleanup) is a separate opt-in.
- Package pressure recovery runs before the upgrade. Ordinary cache cleanup
  runs after tool readiness. If cleanup fails, setup reports an
  incomplete result and returns nonzero; installed tools are retained. Resolve
  the cleanup error and rerun setup.
- This local profile saves a private successful selection for later maintenance,
  rather than a generic host configuration for `patch`, `deploy`, or `cmd`.
- If a CachyOS mirror or DNS lookup fails, fix the resolver or mirror through
  CachyOS's normal maintenance workflow and retry your selected installer.
- If the upgrade replaces the Python minor version running setup, rerun setup
  with the updated interpreter to finish. Recreate a development virtual
  environment if its base interpreter version was removed.
- After package installation, setup reports pending `.pacnew`, `.pacsave`, and
  `.pacorig` files visible in a read-only scan of pacman's package database.
  Use `sudo pacdiff --output` to inspect the package database as root.
  See the [pacdiff manual](https://man.archlinux.org/man/pacdiff.8.en).
  Mirror list `.pacnew` files are counted separately because
  `cachyos-rate-mirrors` maintains the live lists. Merge
  `/etc/pacman.conf.pacnew` by hand. The packaged file can omit your CachyOS
  repositories, so overwriting yours would drop them.
- `--repo` clones only a missing repository. An existing destination must be a
  Git repository with the requested origin and must be writable by you; setup
  does not delete or repair conflicting directories.

## Cleanup during setup

Every setup run checks for package-cache pressure before installing tools and
performs ordinary cleanup after tool readiness. It installs
`pacman-contrib` to order package versions with `pacsort`. Setup leaves
cleanup scheduling to the workstation and updates the
[weekly cleanup](#optional-weekly-cleanup) only where you enabled it.
[pacsort manual](https://man.archlinux.org/man/pacsort.8.en)

Current CachyOS already offers cache cleanup in Shelly's Utilities page, and
`paccache` is available through its repositories. This setup pass adds the
conservative retention rules below; it does not replace or reconfigure existing
distro cleanup or update tools. AUR build caches, including Shelly's, stay intact.

- **Package downloads:** retain the newest two complete cached versions per
  package and architecture, the currently installed version, and any archive
  downloaded, accessed or modified within 14 days. The download date is when
  the file arrived in this cache, not the build date pacman copies from the
  mirror. Only recognized, root-owned regular
  archives and their signatures directly in `/var/cache/pacman/pkg` are
  eligible. Setup previews without sudo, then rechecks candidates before removal.
  Package transaction locks defer cleanup. Partial downloads beside the
  archives, symlinks, custom cache locations, and AUR build trees are
  preserved. Partial files do not count toward retention. Multiple archive
  formats of the same package version count as one version. Packages are never
  uninstalled, including orphaned packages.
- **Interrupted downloads:** remove a `download-XXXXXX` directory that an
  interrupted pacman transaction left in the cache once it and all of its files
  have been idle for the same period. Directories containing anything other
  than regular files are preserved.
- **Low-space package recovery:** when `/var/cache/pacman/pkg` has less than
  2 GiB available or fewer than 10,000 free inodes, the early pass retains one
  complete cached version per package and architecture, any archive downloaded,
  accessed or modified within seven days, and every currently installed version. It uses
  the same path, ownership, transaction-lock and identity checks and stops
  selecting archives when capacity recovers. Already selected signatures
  finish with their archives.
  If `pacsort` is not installed yet, the early pass reports that limitation;
  the later ordinary cleanup follows installation of `pacman-contrib`.
- **Developer caches:** reuse the shared user-cache policies for npm/npx, pip,
  uv, Go, Codex, and Electron downloads. Only known rebuildable caches are
  pruned; size/age limits and free-space checks control larger evictions.
  Active tool/process checks defer cleanup where applicable. Codex temporary
  files expire after seven days when Codex is idle; configuration, login files,
  sessions, databases, plugins, and repositories are preserved.
- **Agent releases and logs:** retain the current, rollback, and running Codex
  releases. T3 numbered log rotations are bounded to 14 days and 256 MiB per
  environment, covering both desktop `~/.t3` and the isolated managed web
  directory. Current logs and T3 databases are preserved.

Preview or apply package-cache cleanup from this checkout:

```fish
python3 common/cachyos_cleanup.py --dry-run
sudo python3 common/cachyos_cleanup.py --apply
python3 common/cachyos_cleanup.py --pressure --dry-run
# Apply the pressure policy only while the cache filesystem is low:
sudo python3 common/cachyos_cleanup.py --pressure --apply
```

The helper reports archive/signature counts and file bytes. Setup's `--dry-run`
shows the cleanup steps without inventorying or changing the machine. Cleanup
errors make setup incomplete and request a rerun; installed tools remain in
place. Deferred cleanup can run on a later setup invocation.

## Optional weekly cleanup

On an established CachyOS workstation with `pacman-contrib`, `util-linux` and
systemd, run the following from a trusted, reviewed Basaltwater checkout as
the desktop user. Use a clean source tree because the installer copies Python
modules from `lib/` for privileged use.

```fish
sudo /usr/bin/bash scripts/cachyos-cleanup/install.sh
systemctl list-timers "basaltwater-cachyos-cleanup@$USER.timer"
journalctl -u "basaltwater-cachyos-cleanup@$USER.service" -n 30
```

The installer previews both policies before enabling a persistent weekly
system timer. A missed run can catch up after boot with up to an hour of
random delay. The root-owned copy under
`/usr/local/lib/basaltwater-cachyos-cleanup` runs independently of the checkout.
While the timer is enabled for your account, setup and `basaltw refresh` rerun
the installer with the same package policy when that copy or its units differ
from the Basaltwater source. A failed update keeps the previous copy. After
changing the source another way, such as with `basaltw channel`, run the
installer again.
The launcher checks protected processes and drops privileges for the cache
worker. This lets it retire superseded Codex backups even when the desktop
account cannot inspect every process. It keeps the recorded rollback and
running releases. Incomplete observations still defer removal.

The job runs the shared [user cache policies](../agents/storage-cleanup-caches.md)
including eligible Podman images and [older `--build-on` attempts](../agents/contributing/build-setup-history.md#automatic-retention),
then the selected pacman policy. It never runs upgrades or pressure recovery. Existing distro timers stay unchanged.
For future disposable build trees, use
`basaltw agent storage register-artifact --keep-days 7 --json` and write
reproducible output into the returned path. Keep reports and source elsewhere.
Only registered scratch directories qualify for that policy.

For a smaller download cache, preview the compact policy and select it when
installing or refreshing the timer. The installer records the selection in
the root-owned deployment. Running it again without the flag restores the
ordinary two-version policy.

```fish
python3 -I common/cachyos_cleanup.py --compact --dry-run --json
sudo /usr/bin/bash scripts/cachyos-cleanup/install.sh --compact-packages
```

Compact cleanup keeps the newest complete download per package and
architecture. It keeps two for the boot, kernel, firmware and graphics
families listed in `_ROLLBACK_PACKAGE`. It also preserves installed versions,
the 14-day window, partial downloads and linked files, and removes the same
interrupted downloads. For an immediate package-only pass after installation, run
`sudo /usr/bin/python3 -I /usr/local/lib/basaltwater-cachyos-cleanup/common/cachyos_cleanup.py --compact --apply --json`.

To stop future runs for this account, use
`sudo systemctl disable --now "basaltwater-cachyos-cleanup@$USER.timer"`.

## Skills, diagnostics, and boundaries

Codex and OpenCode receive the [shared skills](../agents/agent-skill-catalog.md),
project adoption and CachyOS workstation, workspace and desktop guidance
under `~/.agents/skills`. Selecting or retaining T3 adds T3 and preview guidance.
[Search local procedures](../agents/agent-skills.md#search-local-guidance).
Claude receives the selected catalog under
`~/.claude/skills` and Antigravity under `~/.gemini/config/skills`.
Antigravity keeps its own context settings. Standard VM, XRDP, gateway,
managed-Playwright, and Godot-web skills are not installed. The preview skill uses
only tools exposed to the session and existing project/browser alternatives.
Personal skills are
preserved. The desktop skill covers autonomous Blender/Inkscape and other
application edits, scripting, editable sources and verified exports. The manifest
uses direct native launch commands instead of Debian XRDP commands.

The shared `basaltwater-subagents` skill provides the same local worktree
lifecycle, worker handoffs, and cost-aware OpenAI model guidance as Debian.
`basaltw agent workspace` and `basaltw agent models` run locally as the desktop
user, without SSH or provisioning. Project policy and reviewed outcomes let
agents evaluate new model IDs without upgrading Basaltwater. Use standard
service and supported safe efforts; fast service, `max`, and `ultra` require an
explicit user selection. See [subagent workflows and model choices](../agents/agent-subagents.md).

Selecting a supported desktop application installs Python GObject, AT-SPI,
GStreamer, its base/PipeWire plugins, GTK3, libxkbcommon and libkscreen
prerequisites. Setup starts no control helper. From KDE, use `basaltw desktop --native doctor`, then
`basaltw desktop --native start`; the owner must select one monitor and allow
keyboard/pointer access in KDE's portal dialog. `handoff` opens the human control
window even while the helper is stopped or agents are blocked. It offers enabled,
human override, and disabled states, plus separate stop/revoke controls. Human
override defaults to 15 minutes, with an indefinite option; permission survives
restarts. Backend lifetime is unlimited by default, with optional expiry through
`start --session-seconds` or `renew`. `stop` closes only automation, preserving KDE,
applications and agent permission. `start --remember` opts into a reusable portal
grant where KDE supports it, after initial owner approval; `revoke` removes saved
access. There is no login autostart. Enabled agents can request display wake with
`basaltw desktop --native wake`, then verify a fresh capture. See
[persistent control](desktop-control.md) and [native control and limitations](cachyos-desktop.md).

The read-only desktop doctor reports package versions, user-bus sockets, and
PipeWire, WirePlumber, the `t3code-bin` package, and managed/upstream T3 unit state.
An inactive managed T3 service is expected in desktop mode:

```fish
basaltw local cachyos-doctor
basaltw local cachyos-doctor --json
basaltw local cachyos-doctor --attention --json
```

`--attention` keeps every deferred/failed observation and counts omitted
successes; omit it when successful checks or versions matter. See
[read-only diagnostics](cachyos-maintenance.md#read-only-diagnostics).

It does not install, launch, capture, open listeners, or write a report. A
successful report proves only the observations it lists; it does not prove GPU
rendering, desktop input, provider authentication, or an end-to-end thread.
The command runs without the Debian maintenance confirmation, including with
`--json` in a noninteractive session. Browser observations recognize Chromium,
Firefox, Cachy Browser, [LibreWolf](https://archlinux.org/packages/extra/x86_64/librewolf/)
(`librewolf` or `librewolf-bin`), Brave (`brave-bin`) and
[Brave Origin](https://packages.cachyos.org/package/cachyos/x86_64/brave-origin-bin)
(`brave-origin-bin`).
An absent optional browser
package does not mean there is no usable browser; custom installations are not
inventoried, and the doctor does not launch a browser to test it.

The doctor loads the validated saved selection: a missing selected T3 package,
inactive selected web service, or broken selected CLI is reported as failed.
An invalid or unreadable saved selection produces a failed configuration
observation; missing setup history remains normal absence. Inspect the local
record and rerun an explicit setup selection to restore selection-aware checks.
The doctor queries the named packages together using
[`pacman -Q`](https://man.archlinux.org/man/pacman.8.en). It checks the same
required packages as setup, including `pacman-contrib`, UFW for managed firewall
rules and native npm for `--node` or `--update-nvm-npm`. For example, a
user-local npm can pass `tool.npm` while a missing native package fails
`package.npm`. Tools that setup accepts from PATH, such as Vim, still use
command checks. If many packages become inconclusive together, check
`pacman -Q` locally for database errors.

Desktop selections also check managed login startup and verify that the T3
launcher, `AppRun` and Electron binary are executable and owned by `t3code-bin`.
`service.t3code` reports current web service activity. `startup.t3code-web`
checks login enablement separately. Web mode needs persistent enablement.
Desktop mode expects the managed web service to be stopped and disabled or
absent. An upstream T3 unit blocks setup for either mode even when inactive.
If the user bus is unavailable, repeat the checks in the desktop session.
The doctor uses setup's search order for selected tools, checking `~/.local/bin`
and `~/.opencode/bin` before the inherited PATH. It checks media, graphics,
desktop, streaming, sysadmin, and publishing commands without launching them.
For Material Maker, butler, and SteamCMD, `software.*` reports package presence
and `tool.*` checks that the package owns the first executable found. If only
the latter fails, check for a missing command or a PATH override.
Remmina's selected protocol and secret storage dependencies are checked as packages.
Missing unselected browsers remain informational. It also reports failed units,
root and home filesystem capacity, booted kernel module presence,
firmware/encryption observations,
non-loopback listeners, and potentially broad saved UFW input rules, including
port ranges and Sunshine UDP. It distinguishes broad allows preceded by covering
unconditional denies from uncovered or unparsed rules needing review.
Incomplete listener output leaves unconfirmed ports deferred. The doctor skips
a rules file if it is unreadable, symlinked, larger than 1 MiB or contains a
line longer than 8,192 characters. It still flags broad rules found in the
other file. It never elevates privileges. Saved rules do not prove effective
packet filtering.
When SSH policy is saved, it checks managed service activity and boot enablement
and reports an active password bootstrap window separately. These observations
do not verify authentication, key usability, or client connectivity.
When Sunshine is selected, it checks the user service and, if `vainfo` is installed,
VA-API encoding profiles without starting capture. A crashed Sunshine service is
reported as failed; an inactive service may reflect an intentional quit.
`startup.sunshine` separately checks persistent login enablement, so an enabled
service quit for the session is distinguished from disabled or temporary startup.
`health.mirrors` separately identifies a failed CachyOS mirror refresh service
and points to its local journal and DNS/connectivity checks. It does not contact
mirrors, retry the service, or verify mirror freshness. See
[mirror recovery](cachyos-diagnostics.md#mirror-refresh-failures).
`health.system-units` and `health.user-units` count failed units without naming
them. Failed one-off `systemd-run` commands are counted separately as deferred.
They stay listed until `systemctl reset-failed` (`systemctl --user reset-failed`
for the user manager) clears them.
`health.package-configs` counts pending `.pacnew` and similar files. When the
[weekly cleanup](#optional-weekly-cleanup) is installed,
`maintenance.weekly-cleanup` checks its last result, its timer and whether the
installed copy matches the source.
Update observations use existing pacman metadata and show when it last changed.
It may be stale and does not cover AUR releases. Sync database errors leave the update count unknown even
when local package versions are readable. Setup prints the same host observations before installing
packages.

Check `health.restart` for the same best-effort restart advice printed after
setup and refresh. A core package can change after boot even while
`health.kernel` finds the running kernel's module tree. Restart recommendations
and incomplete checks both appear in `--attention` as deferred. Read the reason
to distinguish them. Basaltwater never reboots CachyOS automatically. Follow
distro and firmware notices too. See
[restart notices](cachyos-refresh.md#system-restart-notices).

To check your first setup, record its CachyOS, Plasma, kernel, GPU/driver,
and tool versions; authenticate an agent; complete a small edit/test task and
disposable worktree; and, when selected, test a T3 thread, terminal command,
logout/login, and the intended loopback or LAN listener. Test Godot,
Vulkan/OpenGL, audio, and media on the actual GPU. Repeat
the relevant checks after a normal CachyOS update and record AMD and NVIDIA
results separately.

For contributors, `plugins/cachyos.py` owns composition, `lib/cachyos.py` owns
the local support boundary, and `common/cachyos_steps.py` owns target-side
operations; `common/cachyos_t3.py` owns staged T3 activation and recovery.
`common/cachyos_cleanup.py` owns package-cache pruning. Arch package inputs use
`lib.validation.validate_arch_package_name`, which accepts the distro's
underscore and `@` characters without loosening APT validation. The
CLI routes local targets directly to the CachyOS runner; remote controllers use
`lib/cachyos_remote.py` to stage source and execute that same target boundary
as the existing desktop user. Keep additions explicitly allowed and independently tested;
mock pacman, sudo, downloads, service operations, and hardware probes.

## Later maintenance

For an established setup, use the [maintenance reference](cachyos-maintenance.md)
for updates, saved selections, mode changes, and recovery.

### Upgrade and repeat your last setup

See [saved setup and refresh](cachyos-refresh.md#upgrade-and-repeat-your-last-setup).

### AUR download failures

See [helper diagnostics](cachyos-diagnostics.md#aur-download-failures).

### Switch modes on a later setup

See [mode changes and data boundaries](cachyos-t3-maintenance.md#switch-modes-on-a-later-setup).

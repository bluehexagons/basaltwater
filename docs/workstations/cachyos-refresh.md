# Refresh the CachyOS profile

[Topic index](cachyos-maintenance.md)

Use fish from the KDE session as the account that owns the installation.

## npm updates

Setup and refresh upgrade the system `npm` package through `pacman -Syu`.
`--node` explicitly selects the native package even if a user-local npm comes
first on `PATH`. Check the system version with `/usr/bin/npm --version` and a
project's selected version with `basaltw node exec -- npm --version`.

If `/usr/bin/node --version` reports a missing shared library after a full
upgrade, the installed Node build may need to be rebuilt for the current
library. Check the CachyOS repository for a compatible build and install it
through Pacman. Avoid downgrading the library on its own or symlinking it to a
different ABI. [Arch Linux system maintenance](https://wiki.archlinux.org/title/System_maintenance#Partial_upgrades_are_unsupported)

To also keep npm current for one installed Node version under `~/.nvm`, choose
an exact version in your usual setup command or add it to the saved selection:

```fish
basaltw refresh --update-nvm-npm 26.12.1 --dry-run
basaltw refresh --update-nvm-npm 26.12.1
```

Replace `26.12.1` with your installed Node version. Setup takes the same
`--update-nvm-npm` option. The update installs the exact npm release supplied by
the current Pacman package from the public npm registry, checks it against the
selected Node interpreter, and leaves an equal or newer npm installed. Check
the npm requirements of projects sharing that Node version before selecting it.
The option updates npm and its bundled `npx` in the selected runtime. Node pins,
NVM aliases, and other runtimes remain under project or user control.
`basaltw refresh --update-nvm-npm off` clears the saved selection and keeps the
installed npm. To install an exact project-specific npm version, see
[project Node tooling](cachyos-game-development.md#select-each-projects-node-version).

## Codex updates

For deliberate standalone updates outside setup:

```fish
basaltw agent update --tool codex --dry-run
basaltw agent update --tool codex --tools-only-readiness
```

The update checks successful version/help commands and keeps a complete package
snapshot for rollback, including adjacent sandbox and other runtime resources.
It retains the latest snapshot plus any selected or running snapshots; older
validated snapshots are pruned. Update records and backups are private under
`~/.local/state/basaltwater`. Concurrent Basaltwater updates are refused until
the current update finishes. `--tools-only-readiness` avoids gating CLI updates
on the generic VM host/T3 checks, which do not qualify this desktop profile.
Restart Codex/T3 provider sessions when convenient to use the new executable.
Verify a real Codex task in T3 after setup; local login status does not test API
access or the GUI's provider environment. If needed, set T3's Codex **Binary
path** to the absolute launcher path printed by setup, typically
`/home/USER/.local/bin/codex`; keep that stable path across updates.

## Webhook notifications

To add setup-result webhooks while keeping your saved software and access
selection, first upgrade the installed CLI so it recognizes these new flags:

```fish
basaltw upgrade
basaltw refresh --notify webhook 'https://hooks.example.net/infra' \
  --notification-level normal --dry-run
basaltw refresh --notify webhook 'https://hooks.example.net/infra' \
  --notification-level normal
```

Replace the example URL with your receiver's full link. Webhooks report setup
results and weekly maintenance. Setup installs a user timer that checks for
pending retries every five minutes during the desktop session.
`mailbox` is unsupported. The preview sends nothing and hides webhook URLs in
the displayed command. The actual refresh retains the full URL for delivery
and saves it privately only after setup succeeds. A failed run can notify the
targets provided for that attempt, while retaining the previous saved selection.

For a private sender link, run `basaltw refresh --notify webhook -` and paste
the link at the hidden terminal prompt. During upgrade, refresh passes the
selection to the new process through a private memory file descriptor.
Entering a literal URL on the command line can expose it in process listings
and shell history.

Refresh recognizes saved HTTPS panel bearer links automatically. For a private
IP with an unknown issuer and no explicit TLS policy, refresh uses
[first-use LAN enrollment](../services/notifications.md#upgrade-a-saved-token-only-link).
The initial download relies on a trusted LAN. Use a verified panel hash or
`--notification-strict-https` on shared networks. No token re-entry is needed.

Repeatable `--notify` adds targets without exact duplicates. A new link
with a verified CA hash replaces prior bearer links for the same HTTPS panel
host, port and `/api/v1/notifications` path. The replacement inherits the
event filter and disabled state. If several links would merge and their
filters differ, use `basaltw notify replace` for each destination instead.
Refresh rejects a token-only
replacement of a pinned link. Run a full setup to remove a pin intentionally.
Omitted options
preserve saved targets, level, and HTTPS policy. Use
`basaltw refresh --notification-level off` to pause delivery; restore `normal`
to receive completion/failure results again. `warning` or `error` keeps only
failures. By default, HTTPS checks the system store first and trusts valid
self-signed certificates with sanity checks and warnings. Renewals using a
directly self-signed receiver's remembered public key work automatically. Use
`--notification-strict-https` to require system or configured CA verification,
or `--notification-ca-file PATH` to enable strict verification with an
additional CA. Use `--notification-allow-unverified-https` to disable
certificate checks completely. Use `--notification-ca-file ''` in the same
command to clear a saved CA bundle.
Use [local notification management](../services/notifications.md#manage-notifications-on-the-sender)
to replace, filter, disable or remove a destination without repeating setup.
Run `basaltw notify test --probe-only` for a credential-free HTTPS check.

Targets, including any credentials in the URL, are retained in the user-owned
`0600` `last-setup.json` and `last-report.json`; keep both private. A receiver
failure warns without failing an otherwise successful setup.

The separate `0600` `last-notification.json` records aggregate delivery status,
target count, timestamp, a digest of the target selection and policy, and fixed
failure categories when delivery fails. It contains no endpoint URLs, tokens,
or exception text. Run `basaltw local cachyos-doctor` to inspect it without contacting
receivers. Delivered means every eligible target accepted the setup event;
failed can include partial delivery, failed CA enrollment, or a failed HTTPS
check. Successful setup at `warning` or `error` enrolls a pinned CA and checks
the HTTPS listener without posting an event. The doctor defers records from
different selections or older completed setups. Setups made before this
record was introduced have no historical delivery evidence. The setup report
marks its own notification pending because delivery happens after it is saved.

If only default-policy certificate checks fail, doctor shows a warning as
`deferred`. The receipt still records incomplete delivery. Explicit strict
checking, CA files, pins and unrelated delivery failures retain `failed` status.

For an HTTPS certificate verification failure, check the receiver hostname and
certificate chain. For a private CA, obtain and verify the CA through a trusted
channel, then pass its absolute PEM path using `--notification-ca-file` on your
next refresh. [Verify a private CA](../services/client-ca-trust.md#obtain-and-verify-the-public-certificate)

Verify the event in the receiver after applying the flags; an accepted request
does not prove downstream processing. See the
[notification guide](../services/notifications.md) for payload, TLS, token, and retry details.

## Reruns, updates, and repositories

### Upgrade and repeat your last setup

After a successful `agent_cachyos` setup, use this from your KDE terminal as
the same user, without `sudo`:

```fish
basaltw refresh --dry-run
basaltw refresh
```

`refresh` upgrades Basaltwater to the latest source on the selected channel
(`dev` follows `main`), then starts the updated code with the last successful
setup selection. Version/commit channels remain pinned, just as with
`basaltw upgrade`. Setup runs even if Basaltwater was already up to date.
The dry run displays the saved command and setup plan without fetching source,
upgrading, installing, or changing the saved selection.

If the preview reports that refresh requires a managed upgrade channel, run
`type -a basaltw` in fish. A development virtual environment can put its own
launcher first on PATH. For a standard workstation installation, preview with
`~/.local/bin/basaltw refresh --dry-run`. To check changes in a source checkout
without an upgrade channel, use `python3 basaltwater.py setup agent_cachyos
localhost --codex --dry-run` with your intended flags.

`refresh` may run in a local or remote T3 terminal that permits `sudo`. If
preflight reports `NoNewPrivs=1` or `sudo` reports that the “no new privileges”
flag is set, open Konsole from KDE outside T3 Code and rerun `basaltw refresh`
as the same desktop user, without `sudo`. Include any flags from the failed
attempt. The flag is inherited by child processes, so a new shell in the same
restricted session inherits it too. `basaltw refresh --dry-run` still works
there because it only previews the plan.

CachyOS keeps the interactive terminal for package-review and sudo prompts.
Selected T3 startup, reload and mode changes run independently after every
setup step, saved result and notification finishes. Use the printed journal
command to check the worker's outcome even after the transient units unload.
In web mode, the journal reports
successful activation and HTTP readiness. In desktop mode, the command reads
from the start of the unit journal because application logs follow the handoff.
The worker becomes the launched app and stays active for its lifetime. The
one-shot timer can stay loaded while that service runs, with no next trigger.
Verify an authenticated provider turn and terminal after activation. The final
reload can disconnect the setup terminal, so save active work first. Concurrent
setup or completion work is refused until the current operation finishes.

If the terminal closes before you save the journal command, check local doctor
and the recent completion units from the same account:

```fish
basaltw local cachyos-doctor --attention
journalctl --user -u 'basaltwater-t3-completion-*.service' \
  --grep '^(Starting T3 desktop|T3 (desktop (has already|closed|launch deferred|refresh failed)|web activation completed|completion superseded))' \
  -n 20 --no-pager
```

A deferred `configuration.t3-completion` observation means the staged
activation record is still present. It covers desktop shutdown and synchronous
launch errors as well as web activation. Match the journal time to the setup
run to distinguish work in progress from failure or interruption. A previous
web runtime can remain active after rollback. Desktop handoff records the
attempt to launch the app. For a later app startup failure, use the latest
entries for that specific service with `journalctl --user -u UNIT -n 30 --no-pager`.

The private record is `~/.local/state/basaltwater/cachyos/last-setup.json`.
Setup and refresh check the 64 KiB saved selection limit during preflight,
including dry runs. If the combined selection is too large, shorten the
repository or webhook list. A full setup can replace an oversized older record.
The adjacent private `last-report.json` records completion time, source commit
and channel (when available), selected tool/package versions, and diagnostic
observations including warnings. It is informational, not replay input. A
receipt failure warns without discarding a successful saved selection.
It saves supported setup options, including provider selections/exclusions,
T3 mode, optional tools, repositories, workspace, web bind/port, and webhook
targets/policy. It does not copy authentication files or save provider
credentials; webhook URLs may themselves contain receiver credentials. The record is
written only after all setup steps, including cleanup, succeed. A failed or
interrupted run and a dry run leave the previous successful selection intact.
Saved commands explicitly include or exclude every currently supported agent,
so changes to profile defaults do not select an unwanted agent during refresh.
Records written by older versions may omit optional-agent exclusions; repeat
your full setup command with the updated code to save those exclusions.

**First use after upgrading from an older checkout:** run `basaltw upgrade`,
then run your usual full setup command once. Older CachyOS runs did not save
their options, so refresh cannot recover them from installed packages. For
example, to establish the desktop selection:

```fish
basaltw setup agent_cachyos localhost --t3code-desktop --node --python --git-lfs --codex
```

To add software without repeating your saved flags, use:

```fish
basaltw refresh --material-maker --etcher --butler --steamcmd --dry-run
basaltw refresh --material-maker --etcher --butler --steamcmd
```

Refresh accepts the supported CachyOS setup flags (`refresh --help` lists them).
Unspecified options are preserved. Boolean and single-value options override
saved values; repeatable repositories, access sources, and webhook targets are added without
duplicates. Agent selections/exclusions override their saved opposite for that
provider. `--no-access-source` clears saved explicit sources; combine it with
`--no-lan-access` to close managed remote access. Selecting a T3 mode replaces
the saved mode; switching to desktop clears the old web bind/port.
Conflicting or invalid new options stop before upgrade. A successful setup
saves the combined selection; after a failed attempt, repeat the added flags
when retrying. Omitting an option does not remove it; software `--no-*` flags
stop managing a selection, without uninstalling it.

An older installed CLI cannot recognize newly added flags. Run `basaltw upgrade`
once first to acquire this refresh interface and any new options.
Alternatively, rerun `setup` with all desired options. That successful run
replaces the record rather than merging with earlier selections.
Refresh runs the same `pacman -Syu` upgrade as setup. Managed agent CLIs update,
web mode updates and restarts its service, and desktop mode checks for T3 AUR
updates with interactive package review when an update is available. Finish
active work first.

If `pacman -Syu` fails because of a recognized upstream mirror signature or
network error (such as an out-of-sync mirror serving a mismatched `.db` and
`.db.sig`), setup first probes other mirrors already listed in `/etc/pacman.conf`
and its `Include` mirrorlists (verifying signed sync databases with `gpg`) and
retries the full upgrade once via a temporary `pacman --config <tmp> -Syyu`
without modifying `/etc/pacman.conf` or `/etc/pacman.d/*` or weakening
`SigLevel`. When no healthy fallback mirror is available—or when `pacman -Syu`
fails from an upstream package conflict or active pacman lock—setup classifies
the failure, prints recovery guidance, records a warning, and continues updating
independent components such as agents, skills and the T3 web runtime.

During a deferred upgrade, setup stops if a required repository or AUR package
is missing. This includes UFW when managing firewall rules. AUR builds can pull
new repository dependencies, so setup also skips the T3 desktop update check.
It still verifies the launcher, `AppRun` and Electron executable before staging desktop
startup. Once the issue is resolved, run `sudo pacman -Syu` and repeat the
same setup or refresh command to pick up skipped updates.

Missing sudo privileges, insufficient disk space or an unreadable local
pacman database still stop setup immediately. Upstream update failures for already-installed
user-managed agents, existing T3 runtimes, or NVM npm also warn and defer
rather than aborting unrelated steps. When setup completes with deferred
upstream updates, configured notifications send a `warning` summary. You can
also run the mirror-checked updater standalone via `basaltw local cachyos-update`
or directly from a repository clone with `python3 scripts/cachyos_update.py`;
see [mirror signature recovery](cachyos-diagnostics.md#repository-database-signature-mismatches).

Missing or invalid saved options stop refresh before the source upgrade.
An upgrade failure prevents setup. During the local coding tool readiness
step, failures to run an installed command's version check appear in the run
notes as warnings. Setup continues checking the remaining tools and saves the
selection if the setup steps succeed. Git identity and Codex login checks
also warn if they time out. Missing requested commands and a failed
Antigravity version check still fail the readiness step.

If setup fails after a successful upgrade, Basaltwater stays upgraded and
returns setup's failure status. Resolve the error and repeat `refresh`, or run
an explicit setup to change the selection.
On CachyOS this repeats the local `agent_cachyos` profile. Debian also supports
refresh, using its existing target-side record and root setup runner; see
[refresh on Debian](../reference/command-line.md#refresh-this-machine).

### System restart notices

Successful setup and refresh print best-effort restart advice without rebooting
the workstation. Checks look for an existing reboot-required marker, missing
modules for the running kernel, and local package installation times newer than
this boot for that kernel, `glibc`, `systemd`, and the processor's microcode
package when installed. An unused alternative kernel alone does not trigger the
package check. With an NVIDIA module loaded, a different installed
`nvidia-utils` version also recommends a restart, because new applications
cannot use the GPU until the two match. Install times also cover reinstalls,
so this is a conservative recommendation rather than proof that rebooting is
mandatory. Missing or unreadable metadata is reported as unknown or incomplete;
absence of a detected signal does not override CachyOS or firmware notices.
The restart observation itself is read-only and unprivileged.

The package dates use the documented
[ALPM local metadata format](https://man.archlinux.org/man/extra/alpm-db/alpm-db-descv1.5.en).
CachyOS also provides its own
[core-package reboot notification hook](https://github.com/CachyOS/cachyos-hooks/blob/master/cachyos-reboot-required.hook);
continue following its advice after system updates.

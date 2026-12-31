# Install or refresh the Windows profile

[Topic index](windows.md)

## Install

Open PowerShell as the intended account. Allow at least 5 GiB free for the
tools, plus space for projects and dependencies. This invocation adds Node.js
LTS and Python/uv to the [default tool set](windows.md).

```powershell
& ([scriptblock]::Create((irm https://raw.githubusercontent.com/bluehexagons/basaltwater/main/install.ps1))) -Profile agent_windows -Codex -Node -Python
```

Choose one or more providers with `-Codex`, `-Claude`, `-OpenCode` and
`-Antigravity`. For example, replace `-Codex` with `-Claude -Antigravity`.

Append optional flags to the same command:

- `-Sunshine` adds the native Moonlight streaming host.
- `-GameDev -ShaderTools -Godot` adds native game tools, shader validation and Godot.
- `-MaterialMaker` adds the [Material Maker editor](windows-game-development.md#material-maker) through WinGet.
- `-Blender` adds the latest [Blender](windows-game-development.md#blender) through WinGet.
- `-AvTools` adds [FFmpeg and ffprobe](windows-media.md).
- `-ImageMagick -RenderDoc -ObsStudio -Jq` adds [image, graphics, recording and JSON tools](windows-tool-selection.md#image-graphics-recording-and-json-tools).
  Each switch works independently.
- `-StorageDrive F:` selects a mounted NTFS drive for development caches.
- `-Plan` previews selections without applying setup.
- `-NoUpdateSource` reapplies the saved Basaltwater revision while still updating tools.
- `-SkipWingetUpgrade` skips the bulk WinGet upgrade while still reconciling selected tools.
- `-NoRestartT3` skips the T3 Code start/restart after setup.
- `-NoReboot` reports required Windows reboots without restarting Windows.

Rerun the same command to update an existing workstation. Setup automatically
retains saved selections, resolves current Basaltwater source and installs
or updates selected tools, then starts or gracefully restarts T3 Code.
It also runs `winget upgrade --all`, which can update other installed Windows
packages managed by WinGet. Before that upgrade, native and WSL setup prune
stale WinGet downloads left before verification, identified by their bare
SHA-256 filenames. Cleanup checks both the packaged and standalone default
WinGet directories under the current account's temp directory. It keeps files
created or changed in the past 14 days, defers while WinGet or App Installer is
active, and reports any files it could not remove. Named installers, extracted
packages and the Windows Installer repair cache stay in place.
[WinGet download workflow](https://github.com/microsoft/winget-cli/blob/master/src/AppInstallerCLICore/Workflows/DownloadFlow.cpp)
[WinGet temp paths](https://github.com/microsoft/winget-cli/blob/master/src/AppInstallerCommonCore/Runtime.cpp)

Setup reports elapsed times for source staging and the numbered phases.
Package and installer output appears under the phase that ran it.
`-Plan` lists the selected phases before
anything is applied. If your saved installer predates a switch, use the
download command above with the new switches. Its preview summarizes the
combined selections without fetching the new source. Setup checks support
in the downloaded revision before saving changes.
When Windows requires a reboot, setup queues it automatically instead of
restarting T3 immediately; desktop startup uses the next account login.
No resume, source-update or desktop-restart flag is needed. These opt-outs apply
to one invocation and do not change the next run's defaults.

After source staging, native setup installs stable PowerShell 7 if missing and
hands off to it before applying the development tools. It preserves saved
selections and literal arguments and releases the setup lock before re-entry.
The PowerShell 5.1 bootstrap remains usable on a fresh Windows installation.
If WinGet is missing from PATH, setup checks the account's App Installer
alias in WindowsApps and adds that directory to the setup process's PATH after
its version check passes. If WinGet is still unavailable, setup registers
App Installer and tries repair if registration does not suffice.
Setup also adds a Basaltwater Windows Terminal profile and Start Menu development
shell. See [native desktop and project integration](windows-desktop.md) for
artifact opening, UI Automation, screenshots and supervised tasks.

The downloaded root installer relays through a temporary script in a child
Windows PowerShell process with execution-policy bypass. It preserves typed
flags, provider arrays and literal paths, reports failures and removes the
temporary script afterward. The account's saved execution policy is unchanged.
Package installers and selected machine-wide service configuration can ask for
UAC; account tooling and provider logins remain with the intended account.
CI runner registration and managed build-host setup use their existing flags.

To add coding providers while keeping existing selections, preview
`basaltw refresh --claude --antigravity --dry-run` and omit
`--dry-run` to apply. See [tool selection](windows-tool-selection.md)
for older launchers and provider sign-in.

By default, `basaltw refresh` follows a background job. If T3 closes or
you lose the terminal, run `basaltw refresh --status` in a new terminal
to recover the most recently submitted job ID, status and elapsed time.
Check the ID before following or cancelling a specific job. Foreground
`--wait` runs and dry runs do not create jobs.

`basaltw refresh --detach --json` returns the queued `job.id`. Pass that ID
to `refresh --status ID` for the current `job.state`, `refresh --logs ID --json`
for a bounded log excerpt, or `refresh --cancel ID` while still queued.
`refresh --follow ID` streams text, as does an ordinary foreground refresh.

## Setup webhooks

The native Windows profile can send setup and refresh results to multiple HTTP
or HTTPS webhooks. For a Basaltwater panel, open **Notifications → Reveal full sender
link** in the administrator panel and paste the full link at the hidden prompt.
Add these options to the downloaded installer command.

```powershell
-NotifyWebhook '-' -NotificationLevel normal
```

Pass several URLs to the installer as a PowerShell array. Each `'-'` entry
prompts for a link in that position.

```powershell
-NotifyWebhook 'https://hooks.example.net/first','https://hooks.example.net/second'
```

On an existing installation, repeat the refresh flag for each destination.

```powershell
basaltw refresh --notify webhook 'https://hooks.example.net/first' --notify webhook 'https://hooks.example.net/second'
```

Include every destination you want to keep when supplying a list. A refresh
without webhook flags uses the saved destinations. Windows protects saved URLs
with current-user DPAPI. Use a dash in place of a literal link to keep its
bearer token out of shell history and process arguments.
`basaltw info` shows the destination count, delivery level and the latest
recorded setup delivery results. Results list destinations in their saved
order and include HTTP status codes when available. Earlier installations
show no recorded result until setup runs again.

A `failed` result had no HTTP response. Its `Reason` tells you what to check:

| Reason | Check |
| --- | --- |
| `saved-link` | This account cannot read the saved link. Pass every destination again. |
| `name-resolution` | The receiver's host name did not resolve. |
| `connection` | The receiver refused or closed the connection. |
| `certificate` | The TLS handshake or certificate check failed. |
| `panel-ca` | The panel CA on port 8442 was unavailable, or did not match the link or the panel's certificate. |
| `timeout` | The receiver did not respond within 10 seconds. |
| `other` | None of the above applied. |

Use `basaltw refresh --notification-level off` to pause delivery, and set
`normal` to resume. `warning` includes failed and restart-required setup.
`error` reports failures only. `verbose` and `normal` report all setup outcomes.

Windows accepts self-signed HTTPS server certificates by default and still
checks their hostname, validity and server usage. For this fallback the sender
remembers the leaf and public key digests per host and port in the account's
`%LOCALAPPDATA%\Basaltwater\notification-trust` directory. Valid renewals using
the same key work automatically. Older records learn the key during setup or
delivery with the original certificate. When the level suppresses a success
event, setup still checks HTTPS trust without sending the event or bearer
token. Set the level to `off` to skip this check. For a key change use system trust or a
verified panel CA link. A matching self-signed
certificate alone does not establish server identity. Use a panel link with
its verified CA hash to authenticate a private panel. The sender fetches the
public CA from port 8442 and checks its hash before the HTTPS request. See the
[panel sender setup](../services/notifications.md#2-configure-each-sender) for
how to confirm the hash. Redirects are rejected, and bearer links require HTTPS.

A panel link without a CA hash still works when its address is a private IP.
Setup [enrolls the panel CA](../services/notifications.md#enroll-on-a-trusted-lan)
on first use and saves its hash with the link, so later deliveries require that
CA. This first contact relies on the LAN, so use a link with a verified hash on
shared networks. An expired certificate or one for another address is never
enrolled. After the panel CA changes, pass the new link once.

During native tool setup, each qualifying result gets one delivery attempt per
destination with a 10-second timeout per attempt. A failed delivery is reported
in the setup output and saved status. Delivery continues to the remaining
destinations. Preview runs send nothing. This option covers outcomes from the
native tool setup phase.

## Verify the fresh installation

After setup and any requested reboot, open a new terminal as the same Windows
account and check the installation and delivered skills.

```powershell
basaltw info --json
basaltw doctor --json
basaltw doctor --skills --json
```

Use the [Windows account checks](windows-first-checks.md) to verify provider
sign-in, T3 Code, and your first project.

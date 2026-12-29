# Preview and change tool selections

[Topic index](windows.md)

## Review selections from a checkout

The same root installer can preview selections without downloading source,
installing packages, changing PATH or writing skills. An existing installation
normally uses its saved source and selections for the preview. A fresh one
uses the checkout. When you request a source update with options newer than
the saved installer, or specify `-Version REF -Plan`, the checkout uses its
local helpers to preview the combined selections. Setup checks the requested
revision when you apply the changes.

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\install.ps1 -Profile agent_windows -Codex -Node -Python -Plan
```

Omitting `-Plan` follows the normal pinned-source installation flow. Use
`-Version REF` for a reviewed published revision. Setup always saves selections
through this root installer; feature-specific installation wrappers are unnecessary.

`-Node` selects Node.js LTS. Selected npm-based providers also select Node
automatically. `-Python` installs uv and reuses its installed managed Python,
or installs the current stable Python when none is managed. It ignores the
invoking project's version files and configuration. Host Python installation
and executable discovery temporarily clear `UV_PYTHON`, `UV_CONFIG_FILE`,
`UV_PROJECT` and `UV_WORKING_DIR`. Setup restores those values even on failure
and keeps the configured uv cache and installation directories.
It does not replace another installation. Select project Python pins separately.
`-Go` selects Go. No coding provider is installed by default; new setup requires
at least one provider switch. GitHub CLI remains a utility default.

| Provider | PowerShell installer | `basaltw refresh` |
| --- | --- | --- |
| Codex CLI | `-Codex` | `--codex` |
| Claude Code | `-Claude` | `--claude` |
| OpenCode | `-OpenCode` | `--opencode` |
| Google Antigravity CLI | `-Antigravity` | `--antigravity` |

To add providers to an existing Windows installation, preview the combined
plan and then omit `--dry-run` to apply it. Combine any of the provider flags.
Existing providers stay selected on future refreshes. Older scripts using
`-AgentTool` or the deprecated `--agent-tool` list remain supported.

```powershell
basaltw refresh --claude --antigravity --dry-run
```

If `basaltw refresh --help` lacks these flags, use the current checkout
from a separate PowerShell window. Remove `-Plan` to update from main and
add the providers in one run.

```powershell
.\install.ps1 -Profile agent_windows -Claude -Antigravity -Plan
```

After setup, run `basaltw doctor` and `basaltw doctor --skills` in a fresh
terminal. In T3 **Settings → Providers**, select the local Windows environment,
enable each provider and verify a turn in a new Supervised thread.

npm installations use the current account's `%APPDATA%\npm` prefix and
invoke `npm.cmd`, avoiding PowerShell's script-policy restriction on `npm.ps1`.
Setup verifies the shim in that prefix before updating PATH. A failed npm
upgrade logs a warning if the installed shim still passes its version check.
Setup defers the npm upgrade of Codex when its executable or helper is running
from the managed package. The installed CLI still has to pass its version check.
An npm cleanup warning such as `EPERM` on `codex-code-mode-host.exe` can mean
that Windows kept an old executable locked while npm updated the package.
Check whether setup finished and run `basaltw doctor`. To apply a deferred
upgrade, close Codex sessions and run setup from a separate PowerShell window.
Doctor follows PATH order for `.exe` and `.cmd` commands and falls back to the
standard per-user npm, native provider, or WinGet installation locations.
An older terminal can use the executable reported by doctor until it is reopened.

OpenCode uses `@opencode/cli@latest`. For a legacy `opencode-ai` installation,
close OpenCode and its T3 helper and back up OpenCode data before switching.
Win32 setup stops if the old npm package still owns the command in that
prefix. Remove it with `npm.cmd uninstall --global --prefix "$env:APPDATA\npm" opencode-ai`
and rerun setup. For another package manager, use its uninstall command.
OpenCode 2 converts the shared database on first use. Setup and doctor both
require a stable 2.x version. The npm package uses its `postinstall` hook to
prepare the Windows launcher. If npm blocks the hook, review the npm output
and your script policy before retrying. See the
[migration guide](https://opencode.ai/docs/migrate-v1/).

Claude Code reuses an existing executable or installs through WinGet
(`Anthropic.ClaudeCode`). WinGet updates its own package during refresh, while
standalone native installations use Claude Code's updater. Sign in through T3
or run `claude auth login` in the same account. Leave T3's Claude config
directory at its default to use the managed skills under `%USERPROFILE%\.claude\skills`.
Native Windows supports the PowerShell
tool and Git Bash. Claude Code's OS sandbox on Windows requires WSL2.
[Anthropic setup guide](https://code.claude.com/docs/en/setup#set-up-on-windows)

Antigravity reuses `agy.exe`, including the `Google.AntigravityCLI` WinGet
command, or runs Google's PowerShell installer for the current account.
The vendor manages updates to the standalone install. For T3, sign in
inside the Antigravity provider settings. Each T3 instance has its own
login, separate from terminal `agy`. T3 reads managed skills from
`%USERPROFILE%\.gemini\config\skills`. `basaltw doctor` checks the
executable and version without checking the login.
[Google CLI installers](https://antigravity.google/download/#antigravity-cli)
· [T3 provider sign-in](../agents/t3-providers.md#provider-sign-in)

When calling a script directly inside PowerShell, `-T3CodeDesktop:$false`
disables the desktop selection. Windows PowerShell 5.1 cannot pass that switch
value through `powershell.exe -File`; use its `-Command` form for this opt-out.

Setup and refresh start package maintenance with `winget upgrade --all`.
The bulk pass covers applicable installed apps from enabled implicit sources,
including the Microsoft Store when configured. It honors WinGet pins and skips
packages with unknown installed versions. Windows OS updates are handled through
Windows Update. When WinGet completes the bulk pass and reports that individual
upgrades failed (`0x8A15002C`), setup warns and continues. Review the per-package
output in the refresh log. Installer exit code `1602` indicates cancellation,
which can happen when a UAC prompt is missed or declined. Retry the affected
updates when you can respond to prompts. For Visual Studio 2022, you can retry
the update from Visual Studio Installer.

WinGet can also leave out an update without giving a reason, for example when
a per-user app is now packaged for all users. Setup warns when that happens to
a tool it selected. Run the printed `winget upgrade --id ID --exact` command to
retry that update or see WinGet's explanation. If WinGet cannot switch the
installed copy, uninstall it and refresh to install the current package. The
[Vulkan SDK](windows-game-development.md) needs no action, because refresh
installs its new releases side by side.

After the bulk pass, setup installs missing WinGet packages by exact identity
and checks the required tools. An installed package whose upgrade failed stays
at its existing version if it still passes those checks. Setup also updates
npm providers through npm. Required tools that cannot be installed or verified,
explicit restart codes, and unexpected errors from the bulk command still
interrupt setup.
T3 Code is updated too, and its
installer may close the running desktop. If that interrupts a T3 terminal,
the default detached refresh continues independently. For a foreground installer,
resume from a separate PowerShell window using the saved installation.

WinGet's catalog can lag T3's stable release feed. Setup and refresh use the
version available for `T3Tools.T3Code` in WinGet, without a desktop version pin.
Use `winget show --id T3Tools.T3Code --exact --source winget --versions` to see
the catalog versions. If T3 offers a newer stable release, wait for the catalog
or use T3's [built-in updater](https://github.com/pingdotgg/t3code/blob/main/docs/user/updating.md).
Reapplying setup cannot install a release that WinGet has not published yet.

Compare the version in T3's About screen with the
[shared T3 integration baseline](../agents/t3-qualification.md#stable-feature-baseline).
`basaltw refresh` updates the [client workflows](../../common/agent_skills/basaltwater-project-development/references/t3-workflows.md)
in the project-development skill, as well as available packages. Verify an
authenticated provider turn and native terminal in the local Windows
connection. See the [platform reference](../../common/agent_skills/basaltwater-project-development/references/t3-platforms.md#windows-background-service)
for upstream background service ownership.

Windows can ask to allow T3 Code through the firewall once T3 Connect is on.
Read [what that opens](../../common/agent_skills/basaltwater-project-development/references/t3-platforms.md#desktop-app-network-and-tray)
before you answer, and how to keep agents running after the window closes.

The desktop supplies a `t3` command for managed-policy diagnostics. Check
`Get-Command t3` and `t3 --version` in a new terminal before running
`t3 policy show`. If the command is unavailable, use
**Settings → About → t3 command → Install** and reopen the terminal. The app
preserves an existing `t3` command. Read the [platform boundaries](../../common/agent_skills/basaltwater-project-development/references/t3-platforms.md)
for command selection and policy behavior. Windows managed policy disables
desktop-managed WSL environments; successful WSL installation cannot restore
that connection. Preserve policy and request administrator review.

Successful setup or refresh starts the selected T3 Code desktop if stopped,
or requests a graceful close and relaunch to load the updated PATH and skills.
This runs as a separate, limited current-user interactive Scheduled Task after
the successful setup receipt and setup lock release, so refresh can finish from
a local or remote T3 terminal before its desktop closes. The task operates in
its Windows login session and never forcibly terminates T3. It waits up to one
minute for Git commands started from T3 to finish. Git still running after that,
multiple instances, a blocked close, unavailable Task Scheduler, or an account
without an interactive login require a manual close/reopen. A task assigned to
a different Windows login session also requires a manual restart; it does not
touch that session's desktop. With **Settings → Labs → Keep running in tray** on, closing the window
only hides T3, so setup leaves a running app alone. Choose **Quit** from its
tray icon and reopen it. Completion status is printed as a file
under `%LOCALAPPDATA%\Basaltwater\t3-completion`; it contains no provider arguments
or credentials. An app already relaunched after the completion request is kept.

Use `-NoRestartT3` (or `basaltw refresh --no-restart-t3`) to skip this step.
Login startup is still configured. A vendor installer may itself close or
relaunch T3 during an upgrade, independently of setup's completion step.

The PowerShell helpers for setup completion and login run hidden; the T3 desktop
itself opens normally without allocating a separate output console.
Successful desktop setup also registers
`Basaltwater-T3-Login-<account SID>`, a limited interactive task triggered only
by that account's login. It starts a stopped desktop and leaves an existing
instance alone. Quitting T3 keeps it stopped until the next login or setup;
there is no restart loop. You can disable the task in Task Scheduler to pause
login startup; applying desktop setup again enables it. No password or automatic
Windows login is configured.

Optional native desktop streaming is available through the
[Windows Sunshine option](windows-sunshine.md). Append `-Sunshine` to setup or
use `basaltw refresh --sunshine`; it uses the vendor service and is saved for
subsequent refreshes. `basaltw doctor` checks the selected service without
starting it. Pairing and streaming qualification remain manual.

Native setup automatically reboots only when a package installer explicitly
returns a restart-required code (1641, 3010 or WinGet's corresponding mapped
codes), or Windows Update/component servicing reports a required reboot.
Pending file renames/deletions alone are advisory: installers and other apps can
queue routine cleanup for the next natural boot. This queue does not establish
that the development system needs to restart, and setup leaves it untouched.
See Microsoft's [delayed file operation reference](https://learn.microsoft.com/en-us/windows/win32/api/winbase/nf-winbase-movefileexw).

A requirement queues a hidden, limited current-account worker. After setup releases
its lock, a visible desktop dialog explains the reason and restart time, counts
down 60 seconds, and offers **Restart now** and **Later**. Closing the dialog or
pressing Escape also defers the restart. The warning appears even for detached
refresh. A locked, disconnected
or secure desktop, a notification failure, or a suspended countdown defers reboot
instead of restarting unseen. Setup rechecks Windows' requirement before and
after the countdown; a requirement that has cleared does not reboot the PC.
An explicit installer requirement remains authoritative until Windows boots.
Windows can ask you to close apps or block the restart; setup never forces apps
closed. The delay runs in the helper because a positive `shutdown.exe` timeout
implicitly forces closure; see Microsoft's [shutdown reference](https://learn.microsoft.com/en-us/windows-server/administration/windows-commands/shutdown/).
Unreadable indicators alone produce a notice and do not trigger a reboot.
These checks do not establish that every possible restart requirement is absent.
See Microsoft's
[Windows Update restart property](https://learn.microsoft.com/en-us/windows/win32/api/wuapi/nf-wuapi-isysteminformation-get_rebootrequired)
and [pending file replacement limitation](https://learn.microsoft.com/en-us/windows/win32/msi/msisystemrebootpending).

An installer that requires reboot before setup can finish leaves the saved phase
as `restart-required`. Setup queues the reboot and a one-time, hidden continuation
for this account's next login after an actual Windows boot. Logging off and back
on without rebooting does not consume it. Recovery reapplies the same pinned
source and saved selections, preserving the T3 restart opt-out. It disables
further automatic reboots for that continuation to prevent a restart loop;
if another reboot is required, restart and rerun setup deliberately. No password
or automatic Windows login is configured. Other installer failures stop setup
without queuing a reboot.

Use `-NoReboot` or `basaltw refresh --no-reboot` to defer a reboot for one run.
T3 still starts/restarts unless separately disabled. Restart/recovery status is
saved in `%LOCALAPPDATA%\Basaltwater\windows-restart.json`, including the triggering
reasons (package identity and exit code for installer requirements), queued/update
times and countdown deadline. `queued` means the worker is waiting for setup;
`countdown` means the desktop warning is active; `restart-deferred` means Later,
dialog closure or an unavailable desktop prevented reboot; `no-longer-required`
means the requirement cleared. `restart-requested` records a submitted OS request,
not proof that Windows finished rebooting. The OS shutdown event also retains
the reason after later setup runs replace the request. Inspect the request with:

```powershell
Get-Content "$env:LOCALAPPDATA\Basaltwater\windows-restart.json" -Raw | ConvertFrom-Json
```

Choosing Later keeps the interrupted setup's one-time login continuation for a
later manual reboot. If setup was already complete, T3 login startup runs at the
next login; reopen T3 manually if you defer that reboot. Scheduler or shutdown
failures require a manual restart/retry. A later setup run clears prior queued
restart work before applying changes. The WSL profile retains its existing
manual Windows-reboot flow.

For native game builds, Windows tests and packaging, select `-GameDev`; add
`-ShaderTools` for shader validation. `-NodeVersions` independently prepares
fnm for project-selected Node versions. Optional `-StorageDrive F:` uses
`F:\Basaltwater` for runtime versions, development caches and new checkouts
on a mounted NTFS volume. Use `-StorageRoot PATH` for a custom directory;
choose one of these options. The resolved root is saved for refresh/resume.
See [Windows game tooling](windows-game-development.md#storage) for split-storage
setup commands, the layout and validation. See the same guide for the bundle,
copy-and-paste setup, storage limits and project validation commands.
`-Godot` independently installs the standard Godot editor/CLI; existing engines
are reused and checked with `--headless --version`. Setup waits for console or
GUI executables to exit successfully, with a 30-second timeout. Export templates,
.NET/C# and mobile SDKs remain project requirements.

## Image, graphics, recording and JSON tools

Choose any of these independently on the native Windows profile. Setup saves
the selections for refresh and resume. Neither `-GameDev` nor `-AvTools` adds
them automatically. [Windows AV tools](windows-media.md) cover FFmpeg and ffprobe.

| Installer | Refresh | WinGet ID | Setup and doctor checks |
| --- | --- | --- | --- |
| `-ImageMagick` | `--imagemagick` | `ImageMagick.ImageMagick` | `magick --version` |
| `-RenderDoc` | `--renderdoc` | `BaldurKarlsson.RenderDoc` | `renderdoccmd --version` and product metadata for `qrenderdoc.exe` and `renderdoc.dll` |
| `-ObsStudio` | `--obs-studio` or `--obs` | `OBSProject.OBSStudio` | Product metadata for `obs64.exe` and `obs.dll` |
| `-Jq` | `--jq` | `jqlang.jq` | `jq --version` |

Preview the change, then omit `--dry-run` to apply it. Reopen PowerShell
after setup to pick up PATH changes.

```powershell
basaltw refresh --imagemagick --renderdoc --obs-studio --jq --dry-run
basaltw info --json
basaltw doctor
```

If the installed CLI predates a switch, run the current checkout's
`install.ps1 -Profile agent_windows -Resume` with the installer switches.
Pass `-Version` with the full published commit ID if the changes are pending
on a branch. Use `basaltw refresh --no-update-source` to keep that revision
on subsequent refreshes until the changes reach main.

Doctor prints executable paths. WinGet sometimes puts jq directly in its
package directory without creating a link. Setup and doctor check PATH,
WinGet links and the standard user and machine package locations. Open a
new terminal if doctor finds jq but your shell cannot run it.

RenderDoc's command-line tool can be outside PATH. Use the path reported by
doctor to run it from PowerShell without adding the application folder to PATH.

```powershell
$report = basaltw.exe doctor --json | ConvertFrom-Json
$cli = $report.Checks | Where-Object Name -eq renderdoccmd
if ($cli.State -eq 'ok') { & $cli.Command --version }
```

Each command-line version check has a 30-second timeout. For the desktop
apps, setup and doctor check the product name on the executable and its
adjacent runtime library without launching either app. `InstalledVersion`
reports the executable's numeric product version when available. Verify
GPU capture, scenes, audio and recording separately.

## Git for Windows

Git for Windows and its bundled Bash are required for every native profile.
Setup exposes the `git-bash` desktop launcher on the account PATH. For scripts,
use that installation's `bin\bash.exe`; a bare `bash.exe` can resolve to WSL's
launcher. Doctor probes the bundled Bash explicitly with `--version`. Setup
keeps Git's Unix utilities out of the Windows PATH and preserves shell profiles.

Setup enables Git's user-level `core.longpaths` when that setting is absent.
An explicit existing value is preserved, including `false`; repository-specific
settings still take precedence. Without long-path support, Git can warn that a
directory name is too long and omit its contents even while returning success.
This setting covers Git's built-in commands; other Windows tools have their own
path limits, and setup does not change the system-wide long-path policy.

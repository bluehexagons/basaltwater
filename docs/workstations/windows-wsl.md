# Ubuntu WSL on Windows 11

Basaltwater can prepare a fully updated x86-64 Windows 11 desktop installation,
including a VM provisioned separately, for Ubuntu WSL builds and agent tools.
Run setup from the Windows account that will own the build worker and T3 Code
desktop. That account must have administrator rights for initial WSL
installation. Windows Server editions, ARM, and pre-login operation are
outside this release. Basaltwater does not provision VMs or configure the
hypervisor. Windows activation is not a setup prerequisite.

## Use a Proxmox Windows VM

Create and install a Windows 11 x86-64 VM in Proxmox, and configure its CPU to
expose virtualization extensions for nested virtualization. WSL 2 requires
nested virtualization when Windows runs in a VM; see Microsoft's
[WSL FAQ](https://learn.microsoft.com/en-us/windows/wsl/faq). Install Windows
updates, log in as the intended owner, then use the install steps below.
`-T3CodeDesktop` installs T3 Code natively on Windows; on an unmanaged Windows
machine, connect to the Ubuntu distribution under Settings > Sharing & access
as described below. Windows managed policy disables that desktop WSL path. This
is a supported setup path for a manually provisioned guest, but the guest's
creation and lifecycle remain outside Basaltwater setup.

## Install

Apply Windows Updates first, log in as the intended owner, and open PowerShell.
This command downloads the current `main` installer and pins its setup source to
one commit. It may ask for UAC and an Ubuntu password.

```powershell
& ([scriptblock]::Create((irm https://raw.githubusercontent.com/bluehexagons/basaltwater/main/install.ps1))) -Profile server_wsl -BuildServer -T3CodeDesktop -Node -Python -AgentTool gh,codex
```

From Command Prompt, the equivalent one-line entry point is:

```cmd
powershell.exe -NoProfile -ExecutionPolicy Bypass -Command "$p=Join-Path $env:TEMP ('basaltwater-wsl-'+[guid]::NewGuid()+'.ps1'); Invoke-WebRequest 'https://raw.githubusercontent.com/bluehexagons/basaltwater/main/install.ps1' -UseBasicParsing -OutFile $p -ErrorAction Stop; & $p -Profile server_wsl -BuildServer -T3CodeDesktop -Node -Python -AgentTool gh,codex"
```

Once WSL is enabled, setup runs `winget upgrade --all` for applicable installed
Windows packages from enabled implicit sources before preparing Ubuntu. If the
bulk pass completes with individual upgrade failures, setup warns and continues
with WSL. See the [WinGet update guidance](windows-tool-selection.md#review-selections-from-a-checkout).
Setup checks WSL before the numbered phases and prints a resume command if
enabling WSL requires a restart. The timed Windows phases use the same
names as the preview and wrap Ubuntu's own numbered setup steps. When a
GitHub Actions runner is selected, setup configures it after those phases.
Use `-Plan` to preview a fresh setup or `-Resume -Plan` to review saved tools
and Windows integrations. `-LinuxUser`,
`-DistroName`, and `-DistroLocation` select the Ubuntu account, official stable
Ubuntu WSL distribution, and absolute Windows drive directory for a new
distro. Without a distro name, setup selects the newest versioned stable Ubuntu
listed by WSL. Only an explicitly selected existing distro is reused; setup
preserves other distros.
Setup saves whether the selection was explicit and whether installation
successfully created the distro. If an automatically selected name is already
installed, setup stops before Linux preparation. Authorize reuse with the saved
installer's `-Resume -DistroName Ubuntu-XX.XX`, using the exact saved name.
Older saved states lack selection evidence and require the same explicit
confirmation for an existing distro. An interruption after WSL installation but
before ownership is saved also requires explicit confirmation; setup never
assumes ownership from an attempted installation.
Catalog selection handles WSL's null-padded output and excludes preview names.
Before running Linux preparation scripts, setup checks Ubuntu's system Python
and installs `python3` if missing. Python 3.11 or newer is required; an older
system Python stops preparation with remediation rather than upgrading Ubuntu.
Bootstrap probes run explicitly as root;
coding tools and builds still belong to the configured non-root Linux account.
Existing `wsl.conf` settings are retained, including files without a final newline.
Restart intent is saved before account/systemd preparation. After interruption,
resume restarts only the selected distro even if its configuration is already
unchanged; a live PID1 check also detects systemd settings not yet applied.
Setup clears the restart marker and stages Ubuntu setup only after checking that
systemd is PID 1 in the restarted distro. If that check fails, correct the WSL
or Ubuntu configuration and use the saved installer's `-Resume` option.
[Microsoft's WSL systemd guide](https://learn.microsoft.com/en-us/windows/wsl/systemd)
New accounts have root-protected preparation markers under
`/var/lib/basaltwater/wsl-accounts`. An interrupted password prompt is retried
before adding sudo membership or completing preparation. Existing accounts
without a pending managed marker retain their password and lock policy.
Setup syncs the state directory hierarchy and pending marker before creating
an account; a directory sync failure stops preparation before account changes.
Both `-Channel main` and `-Channel dev` currently resolve `main` to a pinned
commit. `-Version REF` overrides the channel. `-Go`, `-Node`,
`-Python`, and `-AgentTool gh,codex,claude,opencode,antigravity` select Ubuntu tools.
`-T3CodeDesktop` installs the native Windows app with WinGet and does not create
a Basaltwater-managed T3 service in WSL. `-BuildServer` installs Git for
Windows and starts a WSL keepalive task at login.
After successful setup, the selected native T3 app is started or gracefully
restarted through an independent current-user interactive Scheduled Task.
The worker waits for the completed setup to release its lock and does not force
termination or relaunch an already replaced instance. A blocked close, multiple
instances, or no interactive login requires a manual restart; see the printed
completion status under `%LOCALAPPDATA%\Basaltwater\t3-completion`.
Setup also prints a Windows restart notice based on available update, servicing
and pending file replacement indicators. Unreadable checks are reported as
unknown; Windows is never rebooted automatically. See the
[native workstation guidance](windows-install.md#install) for the limitations.
For native GitHub Actions jobs with WSL access, see
[Windows GitHub runners](windows-github-runner.md). `-BuildServer` alone does
not register a GitHub runner.

If WSL needs a restart, setup prints an exact `-Resume` command. Restart
Windows, log in to the same account, and run it. The state and pinned source
are under `%LOCALAPPDATA%\Basaltwater`; credentials are never saved in setup
state. Reusing `-Resume` reapplies the pinned setup and updates WinGet and Ubuntu
packages. If WinGet reports a restart requirement, restart Windows manually and
rerun the pinned installer with `-Resume`.
Ubuntu setup requires a successful APT index refresh before upgrading, allows new
dependencies, keeps locally modified package configuration, and prunes obsolete APT
downloads. It also rechecks selected versioned runtimes, including Node.js and uv.
Installed packages are retained. If Ubuntu reports a pending restart, finish
active work first. For `-BuildServer` setups, use the management script's
`stop` and `start` actions to restart the distro and login worker. For setups
without the worker, run these commands in Windows PowerShell. [WSL command reference](https://learn.microsoft.com/en-us/windows/wsl/basic-commands#terminate)

```powershell
$state = Get-Content "$env:LOCALAPPDATA\Basaltwater\wsl-setup.json" -Raw | ConvertFrom-Json
wsl.exe --terminate $state.Distro
wsl.exe --distribution $state.Distro --user $state.LinuxUser
```

WSL and Ubuntu release upgrades are deliberate maintenance; an existing
Ubuntu distribution is not silently replaced. The user may need to log in to
each selected agent after setup. On an unmanaged Windows machine, choose the
Ubuntu distribution in T3 Code's Settings > Sharing & access (Connections in
older clients). See the managed-policy boundary below if it is unavailable.

Setup installs the `basaltw` helper and [WSL skills](../agents/agent-skill-catalog.md)
for each selected coding provider in the Ubuntu account. Codex/OpenCode use
`~/.agents/skills`, Claude uses `~/.claude/skills` and Antigravity uses
`~/.gemini/config/skills`. The Ubuntu catalog includes Linux workspace and
project adoption guidance plus the shared skills. Run
[local search](../agents/agent-skills.md#search-local-guidance) in Ubuntu.
T3 Code must connect to the intended distribution/account to discover
them; a native Windows provider uses a separate home. Use
`basaltw agent manifest /absolute/project --json` inside Ubuntu and check the
active agent's skill list. The manifest's non-CachyOS profile label is generic;
it does not establish WSL service readiness. Rerun installation from updated
pinned source to refresh skills; `Manage-Wsl.ps1 refresh` retains the existing
source revision. See [skill access](../agents/agent-skills.md#access-from-different-sessions).

With `-AgentTool antigravity`, Ubuntu reuses or installs the Linux `agy`
for the saved distro user. In that user's Ubuntu shell, run
`basaltw agent doctor --tool antigravity` to check the executable and run
`agy` to sign in. In T3, select that Ubuntu environment and use its provider
setup and sign-in. The native Windows provider resolves its own executable
and account state. [Provider sign-in](../agents/t3-providers.md#provider-sign-in)

The [shared T3 integration baseline](../agents/t3-qualification.md#stable-feature-baseline)
and [client workflows](../../common/agent_skills/basaltwater-project-development/references/t3-workflows.md)
apply to compatible versions. Update Ubuntu's skills and selected tools using
the source-refresh flow below. Check the Windows client version in About, then
verify an authenticated provider turn and terminal on the intended Ubuntu
connection. Record the installed versions when qualifying this workflow.
Provider variables and secret references resolve in that environment; Windows
`op` presence or login does not qualify Ubuntu access. This profile installs
no T3 systemd service in Ubuntu, so Debian's `t3 service protect` flow is not
a WSL refresh step.

## Managed Windows policy

T3 disables desktop WSL environments when Windows managed policy is
present, even if that policy otherwise allows providers and remote access.
Invalid or unreadable policy also leaves WSL unavailable. Ubuntu preparation,
provider installation and WSL discovery do not establish that T3 may connect.
Preserve policy and have the administrator review the intended environment;
do not remove policy or install a WSL service to repair the desktop connection.

An independently authorized T3 server inside Ubuntu reads that distro's
`/etc/t3code/policy.json`, not Windows policy. Deploying Linux policy does not
re-enable the desktop WSL path, and this profile does not provision such a
service. See the [platform reference](../../common/agent_skills/basaltwater-project-development/references/t3-platforms.md#windows-policy-and-ubuntu-wsl)
and [upstream policy guide](https://github.com/pingdotgg/t3code/blob/v0.1.11/docs/user/managed-policy.md#what-a-policy-does-not-cover).

## Run a native PowerShell job

Native jobs are submitted locally by the logged-in Windows owner. Prepare a
Git checkout on an NTFS volume and commit the job script and its project
inputs. The runner checks that HEAD matches the requested 40-character
revision, fetches the commit into a private Git repository, and runs the script
from an export of the committed tree. A locally modified entry script stops
the job before execution. Other checkout edits are excluded from the export.
Commit edits and supply the new revision to include them. The export supports
regular tracked files, honors committed `export-ignore` attributes, and rejects
revisions containing symlinks or submodules. Git LFS files are exported as
their committed pointers.

Use paths relative to the snapshot for project inputs and outputs. The
artifact path must be absent from the export. The script runs as the Windows
owner and can use host tools and other external inputs. Trusted jobs that use
external dependencies should pin them and record their identities in the
artifact or build logs.

It uploads one artifact only after a successful job. The upload destination must
use HTTPS, accept bearer authentication in an HTTP PUT, and echo the received
SHA-256 digest in `X-Artifact-SHA256`. The receiver should verify that digest
before acknowledging it. The runner refuses URL credentials and redirects, and
requires a successful HTTP status as well as the matching digest.

First save the upload token using Windows user-bound DPAPI encryption:

```powershell
$state = Get-Content "$env:LOCALAPPDATA\Basaltwater\wsl-setup.json" -Raw | ConvertFrom-Json
powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $state.Source 'windows\Save-BasaltwaterToken.ps1')
```

Then run a job from the pinned installation source, using your own checkout,
script, and endpoint. For a first qualification, clone this repository and use
`windows\examples\Smoke-Artifact.ps1`. It produces `out\wsl-smoke.txt`; that
path must be absent when the job starts.

```powershell
$null = New-Item -ItemType Directory C:\work -Force
git clone https://github.com/bluehexagons/basaltwater.git C:\work\project
$state = Get-Content "$env:LOCALAPPDATA\Basaltwater\wsl-setup.json" -Raw | ConvertFrom-Json
$tools = Join-Path $state.Source 'windows'
$commit = (git -C C:\work\project rev-parse HEAD).Trim()
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "$tools\Invoke-BasaltwaterJob.ps1" -SourceDirectory C:\work\project -Revision $commit -Script windows\examples\Smoke-Artifact.ps1 -Artifact out\wsl-smoke.txt -UploadUri https://artifacts.example.test/upload -CredentialFile "$env:LOCALAPPDATA\Basaltwater\artifact-token.dpapi"
if ($LASTEXITCODE -ne 0) { throw 'Native artifact job failed' }
```

These commands bypass script policy only in the child process. The runner
checks the artifact's path again after the job exits, rejecting junctions or
symlinks created in its parent directories during execution.
It retains the snapshot and generated files alongside the result receipt and
logs under `%LOCALAPPDATA%\Basaltwater\jobs`. The receipt records the commit
and the SHA-256 of the source archive before script execution. Jobs have a
one-hour timeout by default, a 50 MiB combined log limit, and a 1 GiB artifact limit.
A Windows Job Object owns
the process tree before the script can run. On normal exit, failure or timeout,
the runner terminates remaining descendants and verifies cleanup within five
seconds before checking artifacts or recording completion. If cleanup cannot
be confirmed, its receipt says `cleanup-uncertain` with no `CompletedUtc`;
inspect owned processes and logs before retrying. On script failure or checksum
mismatch it reports failure and does not report an uploaded artifact.
An explicit retry gets a new snapshot. Run Ubuntu builds in the selected distro
as the configured non-root Linux user; keep Linux workspaces under its native
filesystem rather than `/mnt/c`.

## Manage and recover

Run the management script from the pinned source, choosing
`status`, `start`, `stop`, `refresh`, or `logs`:

```powershell
$state = Get-Content "$env:LOCALAPPDATA\Basaltwater\wsl-setup.json" -Raw | ConvertFrom-Json
powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $state.Source 'windows\Manage-Wsl.ps1') -Action status
```

Add `-Json` to `status` for a result with the saved distribution, worker
state, and native distribution inventory text. Use `-Action logs -Json` to
find up to ten recent `job_receipt` artifacts. Open the returned receipt path
for the recorded job state, source revision, and artifact checksum.
The native artifact runner uses process status and retains its logs and receipt.
The `start`, `stop`, and `refresh` management actions use PowerShell's ordinary
output and process status.

`refresh` updates WSL, Ubuntu packages, selected tools, and eligible WinGet
packages using the pinned Basaltwater source. WinGet's catalogs can lag the
app's own updater. See
[native update behavior](windows-tool-selection.md#review-selections-from-a-checkout).
To advance the source deliberately, run a freshly downloaded installer
with `-Resume -UpdateSource` and optional `-Version REF`; it stages the new
revision for both Windows and Ubuntu before reapplying setup.
Append `-AgentTool antigravity` to that invocation to add Antigravity to
the saved Ubuntu selection.
Fresh setup and resume take the same account-level lock as native workstation
setup before staging source or saving selections. Wait for an active setup to
exit before retrying. A source update is marked `staged` until setup applies it
successfully; a failed handoff does not preserve a stale `complete` phase.
`stop` terminates the selected distribution and interrupts its active
work. The optional login worker keeps WSL available after its terminal closes;
logout, sleep, reboot, or `wsl --shutdown` can still interrupt jobs. Use
`-Resume` after fixing an interrupted installation.
Selected user-managed Codex, Claude Code, and OpenCode tools run the shared
agent updater after installation and skill setup. Tools freshly installed in
that run skip the redundant update; executables owned by an external package
manager remain under that manager's control.

## Run manual Windows CI

The [Windows qualification workflow](../../.github/workflows/windows-manual.yml)
has only a manual `workflow_dispatch` trigger. From GitHub Actions, choose
**Windows qualification (manual)**, select the branch to test, then choose
`native`, `wsl` or `blender`. The same choices are available from a checkout after the
workflow is present on the repository's default branch:

```bash
gh workflow run windows-manual.yml --ref main -f suite=native
gh workflow run windows-manual.yml --ref main -f suite=wsl
gh workflow run windows-manual.yml --ref main -f suite=blender
```

`native` uses a GitHub-hosted x64 Windows Server runner to parse the PowerShell
files and test installer planning and native job success, snapshot isolation,
timeout, log limits, and digest rejection. Upload is replaced by a local test
function; no artifact token or external receiver is needed. A hosted Server
runner cannot qualify the Windows 11 bootstrap or T3 desktop.
Installer recovery tests mock WSL entirely, including explicit distro reuse,
saved ownership, and interrupted systemd restarts. Python account recovery tests
mock account commands and use temporary directories. These checks do not qualify
real Windows/WSL interruption behavior.

`blender` runs only
[`Qualify-Blender.ps1`](../../windows/tests/Qualify-Blender.ps1) on a hosted
runner. It installs Blender from WinGet with the setup code, repeats setup and
renders a small image on the CPU. It then installs an earlier version, upgrades
it and checks that one version remains. The script installs and removes real
software, so run it only on a disposable machine without Blender.

`wsl` runs the native tests first, then uses a self-hosted runner labeled
`self-hosted`, `Windows`, `X64`, and `basaltwater-wsl`. Configure that runner on
an isolated, already prepared Windows 11 x86-64 machine. Start the runner
interactively as the same Windows account that owns the completed Ubuntu WSL
setup; WSL distributions are account-scoped. The WSL job checks Windows 11,
WSL, the Ubuntu distribution, systemd, the installer plan, an Ubuntu setup dry
run with the saved selection, and focused Python tests. It runs version checks
for the installed build tools, selected runtimes and provider CLIs in the
saved Linux user's Bash login environment. Provider sign-in, interactive
terminals and full project builds are separate checks. Its
`distribution` input can name the selected distro explicitly. If omitted, the
job uses the saved setup state. The commands can start the selected distribution
if it is stopped. They leave installed software and setup configuration intact.
Run the same checks locally from a reviewed checkout on the prepared host:

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\windows\tests\Run-WslTests.ps1
```

The first release must be qualified on a Windows machine before declaring
Windows support production ready. Exercise fresh install and restart, WinGet
repair, a deliberate failing job, successful PowerShell artifact upload with a
digest-confirming receiver, upload failure, worker lifecycle, T3 desktop, and
an Ubuntu build. Record the exact Windows, WSL, Ubuntu, and WinGet versions.

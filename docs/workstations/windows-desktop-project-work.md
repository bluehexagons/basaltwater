# Windows desktop project work

[Topic index](windows-desktop.md)

## Terminal and artifact handoff

Setup adds a **Basaltwater** Windows Terminal profile and a **Basaltwater
Development** Start Menu shortcut. These open PowerShell 7 with current account
PATH settings. The Terminal profile is a managed JSON fragment; setup does not
replace personal Terminal settings or select a new default profile. Reapplying
setup refreshes the Basaltwater fragment and shortcut.
MSIX installations use the verified stable app execution alias so the profile
and shortcut continue working when PowerShell's versioned package is replaced.
The native CLI and bounded Windows PowerShell worker rebuild their own module
paths, avoiding incompatible PowerShell 7 modules inherited through intermediaries;
see [Microsoft's module-path guidance](https://learn.microsoft.com/en-us/powershell/module/microsoft.powershell.core/about/about_psmodulepath).

`$PSVersionTable.PSVersion` reports the invoking shell. The prepared development
shell and supervised task guardians use PowerShell 7 (`pwsh.exe`). The public
`basaltw.exe` launcher transports literal argv to Windows PowerShell 5.1 for its
compatibility entry point, and desktop observation/control uses a separate,
hidden worker bounded to eight seconds. Doctor's `worker: WindowsPowerShell-5.1`
identifies that UI Automation backend, which loads Windows' installed .NET
Framework assemblies; it does not mean project commands run in PowerShell 5.1.
Invoke `basaltw` normally from PowerShell 7. Child module-path isolation preserves
the caller's `PSModulePath`; no global module-path changes or shell downgrade are
needed. Keep internal worker functions behind the public CLI. Use
`pwsh.exe -NoProfile -File SCRIPT.ps1` for project scripts that need PowerShell 7.

```powershell
basaltw desktop open 'F:\builds\package.zip' --reveal
basaltw desktop open 'F:\reports\result.html'
basaltw desktop terminal --project 'F:\Repos\game' --msvc
basaltw desktop notify --title 'Build finished' --message 'The package is ready.'
```

`open` uses the file's Windows association; `--reveal` selects it in Explorer.
`terminal --msvc` activates the supported x64 Visual Studio environment inside
that terminal. It does not change global PATH, project runtimes or compiler pins.
Notification delivery depends on the Windows session and notification settings;
task receipts/logs remain authoritative.

## Supervised project tasks

Use [test sessions](windows-test-sessions.md) for disposable profiles,
project-defined readiness, project reservations and retained evidence. The
[game-testing facilities plan](../plans/windows-game-testing.md) records native
input acceptance and the remaining capture, pacing and recovery increments.

For a long T3 workload, submit once without waiting. Save its ID and initial
receipt in private task notes before calling `wait`. Record the executable/runtime
from its dry-run plan, worker source path/revision/dirty state and project revision.
Keep `basaltw info --json` (saved installation), `basaltw doctor --skills --json`
(bundle comparison against saved source) and selected checkout revision separate;
checkout success does not install it. Session-loaded skill revision can remain
unknown. Do not update the worker checkout while its task is active.

After interruption, inspect that same ID with `status`, `logs` and `wait`. Retain
the final receipt with exit/cleanup/timing/truncation and its task/log directory
under `%LOCALAPPDATA%\Basaltwater\development`. Caller wait timeout does not
authorize duplicate work. Project runners may need a verbose option for live detail.

```powershell
basaltw desktop develop --help
basaltw desktop develop doctor --project 'F:\Repos\game'
basaltw desktop develop node build --project 'F:\Repos\game' --dry-run
basaltw desktop develop node build --project 'F:\Repos\game' -- --verbose
basaltw desktop develop exec --project 'F:\Repos\game' -- node.exe script.js
basaltw desktop develop exec --project 'F:\Repos\native' --msvc -- cl.exe /c main.cpp
basaltw desktop develop editor --project 'F:\Repos\godot-game'
basaltw desktop develop run --project 'F:\Repos\godot-game'
basaltw desktop develop import --project 'F:\Repos\godot-game'
basaltw desktop develop status TASK_ID
basaltw desktop develop wait TASK_ID --timeout 120
basaltw desktop develop logs TASK_ID
basaltw desktop develop cancel TASK_ID
```

Tasks return IDs and run through limited interactive Scheduled Task guardians,
independently of the invoking T3 terminal. Project code starts only after its
process has entered an owned Windows Job Object. Basaltwater helper shells use
process-local execution-policy bypass without changing account or machine policy.
Cancellation and timeout settle the Job Object's processes before a terminal
receipt is published. Interrupted or uncertain cleanup blocks setup/reboot.
Inspect the task before retrying.
Failed dispatch never replaces a running or completed guardian receipt.
Terminal publication includes verified Scheduler retirement and private-request
removal. An unregister failure leaves `cleanup-uncertain` with no completed
timestamp, so `wait` cannot report settled work while registration remains.
State readers and publishers share a per-file lock with a five-second acquisition
limit. Publication replaces an existing file from a complete temporary snapshot;
receipt validation and reading hold the same lock. Concurrent CLI polling sees
complete snapshots or an explicit busy error. This coordination covers the
Basaltwater state helpers; direct file readers do not participate in the lock.
`develop status` exits nonzero for failure, timeout, cancellation, interrupted
work or uncertain cleanup; queued/running/complete queries exit zero.

`develop wait TASK_ID [--timeout SECONDS]` polls for confirmed completion, with
a default caller wait of 60 seconds and a range of 1–86400. It returns one JSON
object containing `WaitState`, `TimedOut`, `TimeoutSeconds`, monotonic
`WaitedSeconds` and the authoritative `Receipt`. Exit zero means completed
success; exit one means a completed task failed, was cancelled/timed out, or
needs attention because launch or cleanup is uncertain. Exit 124 means the
caller stopped waiting while the task remained active. Wait timeout and Ctrl+C
do not cancel the task. Task timeout is separate, recorded in `Receipt.State`.
Use `logs` to collect output, and `cancel` only when you intend to stop the task.

Cancellation retires an unstarted task under the setup and guardian locks,
removes its registration and private environment, and prevents late execution.
A running guardian receives a cancellation request; confirm its terminal status.
If that guardian is gone during the same boot, inspect the task and reboot
Windows to establish cleanup. After a real boot, cancellation or setup retires
abandoned work as `interrupted` without replaying it. Scheduler or environment
cleanup failures remain visible and block maintenance.

`exec` accepts a real executable followed by literal arguments after `--`.
For a script, use `pwsh.exe -File script.ps1`; batch files require an explicit
wrapper. `--env NAME=VALUE` applies to the task, and `--msvc` activates Visual
Studio only in its child. Environment snapshots are private and removed after
confirmed cleanup. No artifact-upload credentials are needed. Tasks temporarily
inhibit idle sleep while active and release that request afterward; they do not
change the power plan or disable locking.

MSIX PowerShell can launch a child outside the task's Job Object even when the
script itself runs inside it. Submit the child's executable directly when its
windows, diagnostic evidence or cancellation must be supervised.

`node NPM_SCRIPT` names a script in `package.json`, such as `build`; it does not
accept a JavaScript file path. Arguments after `--` go to that npm script.
It requires a numeric `.node-version`/`.nvmrc` or explicit
`--runtime VERSION` and an already installed fnm runtime. It runs that runtime's
npm and rejects incompatible `packageManager` pins. Other package managers need
an explicitly provisioned executable through `exec`; system Node is not silently
substituted and no runtime is downloaded. To run a JavaScript file, use
`exec --project PATH -- node.exe script.js`, or give an absolute Node executable.
`exec` uses the requested executable and does not select a project runtime.
Godot honors `GODOT_BIN`, then the managed engine selection. Engine
pins, export templates and renderer requirements remain project-owned.

Default task timeout is one hour; `--timeout SECONDS` accepts 1–86400. Logs retain
up to 4 MiB per stream: the first 2 MiB and a rolling last 2 MiB, preserving late
errors. Output below the cap is unchanged. The raw log concatenates the retained
head and tail without an inserted gap marker; discarded bytes belong to the
missing middle. During execution the rolling tail is published periodically;
the final snapshot settles before confirmed completion. `logs` returns the last
64 KiB of retained output. Receipts and logs live in
`%LOCALAPPDATA%\Basaltwater\development`. Headless commands need no input control;
GUI interactions remain subject to desktop handoff and readiness rules.

Nothing removes task records automatically. `develop prune` previews the records
of tasks that finished more than 30 days ago. `--older-than DAYS` accepts 1–3650
and `--project PATH` limits it to one project. Add `--apply` to delete them:

```powershell
basaltw desktop develop prune --older-than 14
basaltw desktop develop prune --older-than 14 --apply
```

Applying permanently deletes each task's receipt, logs, diagnostics and
artifacts, so first copy anything you still need out of the task directory.
Unfinished or unreadable records always stay. A record with open files or a
remaining scheduled task also stays, counts in `in_use` and makes the command
exit nonzero. `matched_bytes` is the size of the matching records, and
`removal_pending` counts records that left the list but still occupy disk space.
The next `--apply` finishes those.

New receipts expose `ExecutionStartedUtc`, `ExecutionEndedUtc` and monotonic
`ElapsedSeconds`. The interval starts immediately before recording/opening the
contained child's gate and ends after process-tree, output and private-environment
cleanup. It includes child startup and cleanup, excludes queue/guardian preparation,
and never uses wall-clock subtraction. Cancellation and timeout include cleanup.
Unstarted, interrupted or uncertain work has no measured end/duration; legacy
receipts retain their original fields without reconstructed timing.
`StreamLimitBytes` is 4194304. Settled `Streams.Stdout`/`Stderr` report `LimitBytes`,
`RetainedBytes`, `DiscardedBytes` and `Truncated`; new head/tail records also
include `RetentionPolicy: head-tail`, `HeadBytes` and `TailBytes`. Unknown
accounting is null, and older prefix-only records are not reconstructed.
Excess bytes continue to drain, including for failed children. `logs` separately
reports `Tails` with returned/omitted byte counts and truncation for each stream.
Tail omission refers to retained bytes, not bytes discarded at the stream cap.

`develop doctor --project PATH [--runtime VERSION]` reports selected
PowerShell, pinned fnm Node, applicable Godot and trusted native Git paths, missing
requirements, and checkout revision/dirty state. It never probes project shims or
launches GUI tools. Git is selected only from Program Files Git installations,
with reparse paths rejected; unavailable/corrupt/unborn metadata stays `unknown`,
and a directory outside a checkout is `nongit`. Dirty state covers staged,
working and untracked changes, with separate `TrackedDirty` and `Untracked`
flags; submodule contents are excluded. Git output is bounded to 8192 characters.
Untracked discovery records presence without retaining a file listing.
Git queries disable hooks, fsmonitor, external diff/text conversion and declared
clean/process filters, ignore inherited Git overrides and global/system config,
and use optional-lock-free bounded queries.

Doctor and `develop node` use the same fnm selection. For example,
`--runtime 22.9` can narrow a project pin of `22` or select Node when no pin exists.
Empty pins, aliases, ranges and conflicting versions produce a diagnostic.
For projects with `package.json`, doctor checks for the selected runtime's
`npm-cli.js` and compares any exact `npm@X.Y.Z` pin with npm's package metadata.
It reports problems in `MissingRequirements` without running Node, npm or
project scripts. Task planning also checks the exact script name.
Use workstation doctor separately for host version health and project commands
for build/render qualification. The recipe adapter remains deferred pending a
reviewed consuming workflow.

### Optional Ninja analysis build

For a project supporting Ninja, use a separate build directory and a project-owned
PowerShell script submitted through `develop exec --msvc -- pwsh.exe -NoProfile
-File analysis.ps1`. Inside that task-local MSVC environment:

```powershell
$ErrorActionPreference = 'Stop'
cmake.exe -S . -B build-analysis -G Ninja -DCMAKE_EXPORT_COMPILE_COMMANDS=ON
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
cmake.exe --build build-analysis --verbose
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
ctest.exe --test-dir build-analysis --output-on-failure
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
if (-not (Test-Path build-analysis/compile_commands.json)) { throw 'Compile database missing' }
```

Select/install Ninja explicitly if absent, apply normal project CMake options and
use a new directory rather than changing the regular generator. Validate SDK
headers/libraries with a disposable executable including `windows.h`, calling a
Win32 function and linking/running successfully; finding `cl.exe` is insufficient.
Point the project analyzer at the generated database. Some LLVM releases
enable no clang-tidy checks by default. For a disposable `main.cpp` without
a project configuration, run the following in the same shell.

```powershell
clang-tidy.exe '--checks=-*,bugprone-*' -p build-analysis main.cpp
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
```

Use the project's own checks for real builds. See
[native input QA](native-input-qa.md) for manual device checks.

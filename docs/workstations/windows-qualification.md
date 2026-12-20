# Local Windows qualification

Use this procedure on the Windows account that owns the native workstation.
Windows testing can remain local; GitHub Actions is not a prerequisite. Keep
Basaltwater host checks separate from project-owned builds and tests.

Copy the [report template](../examples/windows-qualification-report.md) into
private local evidence for each run. Record the exact source revisions, tool
versions, commands, exit codes and unresolved checks. Use `Pass`, `Fail`,
`Blocked` or `Not run`; identify whether evidence came from a command, direct
observation or a user report. A successful reboot reported by the operator is
useful evidence, without implying that interruption recovery was exercised.

## Record the host and Basaltwater source

Run from a reviewed Basaltwater checkout in PowerShell. These commands create
an evidence directory and read selected host/state fields; they do not apply
setup. The source checkout and saved installation can be different revisions.

```powershell
$evidence = Join-Path $env:LOCALAPPDATA ('Basaltwater\qualification\' + [DateTime]::UtcNow.ToString('yyyyMMddTHHmmssZ') + '-' + [guid]::NewGuid().ToString('N'))
$null = New-Item -ItemType Directory -Path $evidence -Force
$revision = (git rev-parse HEAD).Trim()
if ($LASTEXITCODE -ne 0) { throw 'Run from the Basaltwater checkout' }
$changes = @(git status --porcelain)
if ($LASTEXITCODE -ne 0) { throw 'Could not inspect the Basaltwater worktree' }
$state = Get-Content "$env:LOCALAPPDATA\Basaltwater\windows-setup.json" -Raw | ConvertFrom-Json
$windows = Get-CimInstance Win32_OperatingSystem | Select-Object Caption, Version, BuildNumber, OSArchitecture
$graphics = @(Get-CimInstance Win32_VideoController | Select-Object Name, DriverVersion)
[ordered]@{
    CheckedUtc = [DateTime]::UtcNow.ToString('o')
    SourceRevision = $revision
    SourceModified = $changes.Count -ne 0
    SavedRevision = $state.Revision
    SavedPhase = $state.Phase
    PowerShell = $PSVersionTable.PSVersion.ToString()
    Windows = $windows
    Graphics = $graphics
} | ConvertTo-Json -Depth 5 | Set-Content -LiteralPath (Join-Path $evidence 'host.json') -Encoding UTF8
```

Keep raw logs and JSON private: executable paths can identify the account,
and project diagnostics can contain local paths or configuration. Publish only
a reviewed summary. Do not include credentials, environment dumps or personal
hostnames in a committed qualification record.

## Check host health and offline behavior

Use the current checkout's doctor before applying a source update. It reads
the account's saved selections and probes their tools. Capture its exit status
even when a report was produced:

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\windows\Test-AgentWorkstation.ps1 -Json |
    Set-Content -LiteralPath (Join-Path $evidence 'doctor.json') -Encoding UTF8
$doctorExit = $LASTEXITCODE
Set-Content -LiteralPath (Join-Path $evidence 'doctor-exit.txt') -Value $doctorExit
```

An installed current CLI also supports `basaltw doctor --json`. A healthy
report establishes selected executable health and SDK/desktop discovery, not
provider login or project correctness. See the [doctor scope](windows-first-checks.md#verify-this-account).

Run the complete offline suite after Basaltwater setup/diagnostic changes.
It uses temporary state and mocked installers and requires Python 3.11+:

```powershell
$nativeCommand = '$env:PSModulePath = [Environment]::GetEnvironmentVariable("PSModulePath", "Machine"); & .\windows\tests\Run-NativeTests.ps1'
$nativeEncoded = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($nativeCommand))
$nativeProcess = Start-Process powershell.exe -ArgumentList @(
    '-NoProfile', '-ExecutionPolicy', 'Bypass', '-EncodedCommand', $nativeEncoded
) -WindowStyle Hidden -RedirectStandardOutput (Join-Path $evidence 'native-stdout.log') `
    -RedirectStandardError (Join-Path $evidence 'native-stderr.log') -Wait -PassThru
$nativeExit = $nativeProcess.ExitCode
Set-Content -LiteralPath (Join-Path $evidence 'native-tests-exit.txt') -Value $nativeExit
```

Initialize the module path only in that Windows PowerShell 5.1 child. A Python
capture process or another intermediary can otherwise carry PowerShell 7 module
paths into it, causing `Microsoft.PowerShell.Security` autoload failures with
duplicate type-data errors. The encoded command preserves its literal quotes;
the invoking shell and saved user/machine module paths remain unchanged. The
installed native CLI already isolates its compatibility workers. The full suite
uses the 5.1 framework UI Automation assemblies; project tasks still use 7.
Separate raw stdout and stderr capture preserves diagnostics when Windows
PowerShell emits both CLIXML and plain native stderr. Inspect both streams.

Inspect every nonzero result before rerunning. Preserve failure logs and use
the relevant focused test entry point for diagnosis. A successful retry does
not erase the earlier failure. Documentation-only changes need link/content
review; they do not require rebuilding every workload.

## Check real workloads

Run commands from each project's root at a recorded commit and inspect its
worktree first. Use the project-owned pins and Windows instructions; these
checks must remain usable without Basaltwater.

| Workload | Required local evidence |
| --- | --- |
| Native software/game | Select the project's runtime/toolchain pins, use its supported developer shell, and run locked installation, doctor, build and source/native tests. Record generators, budgets, failures and explicit skips. |
| Packages and exports | Use the project's package/export commands and matching templates. Test a fresh extraction outside the checkout with isolated data and an intentional PATH. Inspect actual startup and asset diagnostics; a launcher exit alone is insufficient. |
| Interactive behavior | Use the project's manual QA checklist for rendering, input, audio, resizing/scaling and persistence. Automated startup or GPU fixtures do not establish these results. |

See [Windows game tooling](windows-game-development.md#native-project-qualification)
for host preparation. Optional [Antistatic](../integrations/antistatic/windows.md)
and [snake2d](../integrations/snake2d.md) examples describe their own commands;
neither is a prerequisite for qualifying another project. Tests that reset
settings or scores must use disposable data or backed-up saves.

## Lifecycle and fresh-install boundaries

After an operator-authorized reboot, start a new terminal and T3 session,
check tool discovery, and repeat the relevant workload. Record reboot/login
success separately from setup recovery after an interrupted package install.

Use mocked tests for unavailable drives, unsafe paths and interruption cases
on an active workstation. Live interruption, WinGet repair and missing-package
installation belong on a disposable system. A fresh account on an existing
machine tests account setup while retaining machine-wide packages; a clean VM
is needed to establish their installation from scratch. Leave untested cases
open rather than inferring them from reconciliation on a configured PC.

## Verified baseline

Native coverage includes PowerShell 5.1 and 7, launcher argument quoting and
replacement, skill delivery and freshness, and limited interactive Scheduled
Tasks. The scheduled-task checks covered owned descendant cleanup, bounded log
retention, completion after the submitting CLI exited and terminal-result
retrieval after a caller wait expired.

Use the [Windows testing catalog](../testing/windows.md) for current scoped
results and next checks. Active logoff/reconnect, physical display and GPU,
streaming, audible audio/input, fresh installation and live installer or
reboot interruption still require separate qualification.

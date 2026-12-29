<# Local development API. Dot-source from the native CLI; no setup or upload dependencies.
   Get-NativePowerShell7 is supplied by the native host and returns a verified executable.
   Receipts are deliberately conservative: interrupted guardians require inspection.
#>
. (Join-Path $PSScriptRoot 'Path.Common.ps1')
. (Join-Path $PSScriptRoot 'Development.Session.ps1')
function Get-DevelopmentRoot { Join-Path $env:LOCALAPPDATA 'Basaltwater\development' }
function Assert-DevelopmentPath([string]$Path) {
    $cursor = [IO.Path]::GetFullPath($Path)
    if ($cursor -notmatch '\A[A-Za-z]:[\\/]' -or $cursor -match '[\x00-\x1f]' -or $cursor.Substring(2).Contains(':')) { throw 'Development state requires an absolute local path without streams' }
    if (Find-NativeReparsePoint $cursor) { throw 'Development state cannot use reparse paths' }
}
function Get-DevelopmentSid { [Security.Principal.WindowsIdentity]::GetCurrent().User.Value }
function Enter-DevelopmentStateLock([string]$Path, [int]$TimeoutMilliseconds = 5000) {
    # Readers and publishers share a bounded, reentrant lease across processes.
    $hash = [Security.Cryptography.SHA256]::Create()
    try { $key = [BitConverter]::ToString($hash.ComputeHash([Text.Encoding]::UTF8.GetBytes([IO.Path]::GetFullPath($Path).ToUpperInvariant()))).Replace('-', '') }
    finally { $hash.Dispose() }
    $mutex = [Threading.Mutex]::new($false, ('Global\Basaltwater.DevelopmentState.' + $key))
    try {
        try { $acquired = $mutex.WaitOne($TimeoutMilliseconds) } catch [Threading.AbandonedMutexException] { $acquired = $true }
        if (-not $acquired) { throw 'Development state is busy; inspect the task before retrying.' }
        return $mutex
    } catch { $mutex.Dispose(); throw }
}
function Exit-DevelopmentStateLock($Lock) {
    try { $Lock.ReleaseMutex() } finally { $Lock.Dispose() }
}
function Read-DevelopmentJson([string]$Path) {
    $lease = Enter-DevelopmentStateLock $Path
    try {
        Assert-DevelopmentPath $Path
        if ((Get-Item -LiteralPath $Path).Length -gt 4MB) { throw 'Development state exceeds its size bound' }
        $options = @{}
        if ((Get-Command ConvertFrom-Json).Parameters.ContainsKey('DateKind')) { $options.DateKind = 'String' }
        return Get-Content -LiteralPath $Path -Raw -Encoding UTF8 | ConvertFrom-Json @options
    } finally { Exit-DevelopmentStateLock $lease }
}
function Stop-DevelopmentProcess($Job, $Process, [bool]$Started, [object[]]$Copies,
        [string]$ProcessTimeoutMessage = 'Gated child did not settle.') {
    if ($Job) { $Job.TerminateAndWait(10000) }
    elseif ($Started) {
        try {
            if (-not $Process.HasExited) { $Process.Kill() }
        } catch {
            # Windows can reject Kill when the process exits after HasExited.
            if (-not $Process.WaitForExit(10000)) { throw }
        }
        if (-not $Process.WaitForExit(10000)) { throw $ProcessTimeoutMessage }
    }
    $streamIndex = 0
    foreach ($copy in $Copies) {
        if (-not $copy.Wait(10000)) { throw "Output stream $streamIndex did not settle (task status: $($copy.Status))." }
        $streamIndex++
    }
}
function Write-DevelopmentJson([string]$Path, $Value) {
    $lease = Enter-DevelopmentStateLock $Path
    $temp = $Path + '.' + [guid]::NewGuid().ToString('N')
    try {
        Assert-DevelopmentPath $Path
        [IO.File]::WriteAllText($temp, ($Value | ConvertTo-Json -Depth 20), [Text.UTF8Encoding]::new($false))
        if ([IO.File]::Exists($Path)) { [IO.File]::Replace($temp, $Path, [NullString]::Value) }
        else { [IO.File]::Move($temp, $Path) }
    } finally {
        Remove-Item -LiteralPath $temp -Force -ErrorAction SilentlyContinue
        Exit-DevelopmentStateLock $lease
    }
}
function Get-DevelopmentDirectory([string]$Id) {
    if ($Id -notmatch '\A[a-f0-9]{32}\z') { throw [ArgumentException]::new('Expected a development task ID (32 lowercase hex characters); use the ID returned by develop exec/node/editor/run/import.') }
    $directory = Join-Path (Get-DevelopmentRoot) $Id
    Assert-DevelopmentPath $directory
    return $directory
}
function Get-DevelopmentRecord([string]$Id, [int]$TimeoutMilliseconds = 5000) {
    $path = Join-Path (Get-DevelopmentDirectory $Id) 'receipt.json'
    $lease = Enter-DevelopmentStateLock $path $TimeoutMilliseconds
    try {
        if (-not (Test-Path -LiteralPath $path -PathType Leaf)) { throw "Unknown development task $Id; check the ID and Windows account." }
        Assert-DevelopmentPath $path
        if ((Get-Item -LiteralPath $path).Length -gt 65536) { throw 'Development receipt exceeds its size limit' }
        $record = Read-DevelopmentJson $path
        if ($record.OwnerSid -ne (Get-DevelopmentSid) -or $record.Id -ne $Id -or $record.TaskName -ne ('Basaltwater Development ' + $Id)) { throw 'Development task belongs to another account or has an invalid identity.' }
        return $record
    } finally { Exit-DevelopmentStateLock $lease }
}
function Resolve-DevelopmentProject([string]$Project, [switch]$AllowMissing) {
    if ($Project -and (Test-Path -LiteralPath $Project -PathType Container)) {
        $resolved = (Resolve-Path -LiteralPath $Project).ProviderPath
    } elseif ($AllowMissing -and $Project -match '\A[A-Za-z]:[\\/]' -and -not (Test-Path -LiteralPath $Project)) {
        $resolved = [IO.Path]::GetFullPath($Project)
    } else {
        $description = if ($AllowMissing) { 'an existing local directory or the original absolute path of a missing project' }
            else { 'an existing local project directory' }
        throw "Supply --project PATH naming $description."
    }
    if ($resolved.StartsWith('\\')) { throw 'Use a local Windows project path, not a network share.' }
    Assert-DevelopmentPath $resolved
    return $resolved
}
function ConvertTo-DevelopmentCreationTime([string]$Value) {
    $time = [DateTimeOffset]::MinValue
    if ($Value -cnotmatch '\A[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,7})?(?:Z|[+-][0-9]{2}:[0-9]{2})\z' -or
        -not [DateTimeOffset]::TryParse($Value, [Globalization.CultureInfo]::InvariantCulture, [Globalization.DateTimeStyles]::None, [ref]$time)) {
        throw [ArgumentException]::new('Use an ISO 8601 creation time with a time zone, such as 2026-01-01T12:00:00Z.')
    }
    return $time.ToUniversalTime()
}
function Read-DevelopmentSummary($Entry) {
    # Validates the receipt fields that every saved-task report uses.
    $record = Get-DevelopmentRecord $Entry.Name 0
    $state = $record.PSObject.Properties['State'].Value
    $projectProperty = $record.PSObject.Properties['Project']
    $project = if ($projectProperty) { $projectProperty.Value } else { $null }
    $time = $record.PSObject.Properties['CreatedUtc'].Value
    if ($time -is [DateTime]) { $time = $time.ToUniversalTime().ToString('o') }
    $created = ConvertTo-DevelopmentCreationTime $time
    if ($state -isnot [string] -or $state -cnotmatch '\A[a-z][a-z-]{0,31}\z' -or
        ($null -ne $project -and $project -isnot [string])) { throw 'Incomplete development receipt.' }
    return [pscustomobject]@{ Task = $Entry.Name; State = $state; Project = $project; Directory = $Entry.FullName
        Created = $created; Record = $record }
}
function Get-DevelopmentInventory([string[]]$Arguments) {
    $filters = @{ project = $null; since = $null; until = $null }
    $seen = @{}
    $since = $null; $until = $null
    for ($index = 1; $index -lt $Arguments.Count; $index++) {
        $option = $Arguments[$index]
        if ($option -notin @('--json','--project','--since','--until') -or $seen.ContainsKey($option)) {
            throw [ArgumentException]::new('Usage: develop list [--project PATH] [--since ISO_TIME] [--until ISO_TIME] [--json]')
        }
        $seen[$option] = $true
        if ($option -eq '--json') { continue }
        if (++$index -ge $Arguments.Count -or $Arguments[$index] -like '--*') { throw [ArgumentException]::new("Missing value for $option") }
        $value = $Arguments[$index]
        switch ($option) {
            '--project' {
                try { $filters.project = Resolve-DevelopmentProject $value -AllowMissing }
                catch { throw [ArgumentException]::new($_.Exception.Message, $_.Exception) }
            }
            '--since' { $since = ConvertTo-DevelopmentCreationTime $value; $filters.since = $since.ToString('o') }
            '--until' { $until = ConvertTo-DevelopmentCreationTime $value; $filters.until = $until.ToString('o') }
        }
    }
    if ($null -ne $since -and $null -ne $until -and $since -gt $until) {
        throw [ArgumentException]::new('Task creation-time lower bound must not follow the upper bound.')
    }
    $result = @{ tasks = @(); filters = $filters; truncated = $false; output_truncated = $false;
        scan_truncated = $false; matches_truncated = $false; records_skipped = 0 }
    $root = Get-DevelopmentRoot
    Assert-DevelopmentPath $root
    if (-not (Test-Path -LiteralPath $root -ErrorAction Stop)) { return $result }
    if (-not (Test-Path -LiteralPath $root -PathType Container)) { throw 'Development state root must be a directory.' }
    # Directory names are random IDs, so enumeration order says nothing about
    # age. Rank by creation time before applying the receipt bound.
    $entries = @(Get-ChildItem -LiteralPath $root -Force -ErrorAction Stop |
        Where-Object { $_.Name -cmatch '\A[a-f0-9]{32}\z' } |
        Sort-Object -Property CreationTimeUtc, Name -Descending | Select-Object -First 501)
    $result.scan_truncated = $entries.Count -gt 500
    $records = @(foreach ($entry in $entries | Select-Object -First 500) {
        try {
            $saved = Read-DevelopmentSummary $entry
            if ($filters.project -and -not $saved.Project) { throw 'Incomplete development receipt.' }
        } catch { $result.records_skipped++; continue }
        if (($filters.project -and $filters.project.TrimEnd('\') -ne $saved.Project.TrimEnd('\')) -or
            ($null -ne $since -and $saved.Created -lt $since) -or ($null -ne $until -and $saved.Created -gt $until)) { continue }
        [pscustomobject]@{ task = $saved.Task; state = $saved.State; project = $saved.Project;
            created_at = $saved.Created.ToString('o'); directory = $saved.Directory }
    })
    $result.tasks = @($records | Sort-Object -Property created_at, task -Descending | Select-Object -First 50)
    $result.matches_truncated = $records.Count -gt 50
    $result.output_truncated = $result.matches_truncated
    $result.truncated = $result.scan_truncated -or $result.matches_truncated -or $result.records_skipped -gt 0
    return $result
}
function Test-DevelopmentProcess([int]$ProcessId, [string]$StartedUtc) {
    $process = Get-Process -Id $ProcessId -ErrorAction SilentlyContinue
    if (-not $process) { return $false }
    try { return $process.StartTime.ToUniversalTime().ToString('o') -eq $StartedUtc }
    catch { return $false } finally { $process.Dispose() }
}
function Get-DevelopmentBoot {
    return (Get-CimInstance Win32_OperatingSystem -ErrorAction Stop).LastBootUpTime.ToUniversalTime().Ticks.ToString()
}
function Test-DevelopmentPreviousBoot($Record) {
    $boot = Get-DevelopmentBoot
    if ($Record.PSObject.Properties['Boot'] -and $Record.Boot) { return $Record.Boot -ne $boot }
    return ([DateTime]$Record.CreatedUtc).ToUniversalTime().Ticks -lt [long]$boot
}
function Remove-DevelopmentScheduledTask($Record) {
    $tasks = @(Get-ScheduledTask -TaskPath '\' -ErrorAction Stop | Where-Object TaskName -eq $Record.TaskName)
    if ($tasks.Count) { Unregister-ScheduledTask -TaskName $Record.TaskName -TaskPath '\' -Confirm:$false -ErrorAction Stop }
    if (@(Get-ScheduledTask -TaskPath '\' -ErrorAction Stop | Where-Object TaskName -eq $Record.TaskName).Count) {
        throw 'Development task registration could not be retired; inspect Task Scheduler before retrying.'
    }
}
function Remove-DevelopmentRequest([string]$Directory) {
    $request = Join-Path $Directory 'request.json'
    Assert-DevelopmentPath $request
    if (Test-Path -LiteralPath $request) { Remove-Item -LiteralPath $request -Force }
}
function Complete-AbandonedDevelopmentTask([string]$Id, [IO.FileStream]$GuardianLease = $null) {
    # Caller holds setup.lock. The guardian lock excludes startup/publication;
    # retired receipts prevent an already-dispatched worker from executing later.
    $directory = Get-DevelopmentDirectory $Id
    $lease = $GuardianLease
    if (-not $lease) { $lease = [IO.File]::Open((Join-Path $directory 'guardian.lock'), 'OpenOrCreate', 'ReadWrite', 'None') }
    try {
        $record = Get-DevelopmentRecord $Id
        if ($record.CompletedUtc) { return $record }
        $previousBoot = Test-DevelopmentPreviousBoot $record
        if (-not $previousBoot -and ($record.WorkerPid -or $record.State -notin @('queued','launch-uncertain'))) {
            throw 'Development cleanup cannot be confirmed during this boot. Inspect the task and reboot Windows before maintenance.'
        }
        Remove-DevelopmentScheduledTask $record
        $record.State = if ($previousBoot) { 'interrupted' } else { 'cancelled' }
        $record.CompletedUtc = [DateTime]::UtcNow.ToString('o')
        $record.Message = 'Registration retired without replaying project code.'
        Remove-DevelopmentRequest $directory
        Remove-DevelopmentSessionProfile $record
        Write-DevelopmentJson (Join-Path $directory 'receipt.json') $record
        return $record
    } finally { if (-not $GuardianLease) { $lease.Dispose() } }
}
function Get-DevelopmentStatus([string]$Id) {
    $record = Get-DevelopmentRecord $Id
    if (-not $record.CompletedUtc -and (Test-DevelopmentPreviousBoot $record)) {
        $record.State = 'interrupted'
        $record.Message = 'Work belongs to an earlier Windows boot. Cancel or run setup to retire it without replay.'
    } elseif (-not $record.CompletedUtc -and $record.WorkerPid -and
        -not (Test-DevelopmentProcess $record.WorkerPid $record.WorkerStartedUtc)) {
        $record.State = 'cleanup-uncertain'
        $record.Message = 'Guardian exited without confirming cleanup. Inspect owned process identities and logs before setup/reboot or retry.'
    } elseif ($record.State -eq 'queued' -and [DateTime]::UtcNow -gt ([DateTime]$record.CreatedUtc).ToUniversalTime().AddSeconds(60)) {
        $record.State = 'launch-uncertain'
        $record.Message = 'Worker did not acknowledge launch. Inspect Task Scheduler and use develop cancel TASKID; do not blindly relaunch.'
    }
    return $record
}
function Wait-DevelopmentTask([string]$Id, [ValidateRange(1,86400)][int]$TimeoutSeconds = 60, [switch]$UntilReady) {
    $clock = [Diagnostics.Stopwatch]::StartNew()
    while ($true) {
        $record = Get-DevelopmentStatus $Id
        if ($UntilReady -and -not (Test-DevelopmentSession $record)) { throw [ArgumentException]::new('Readiness waiting requires a --test-session task') }
        $state = if ($record.CompletedUtc) { 'completed' }
            elseif ($record.State -in @('cleanup-uncertain','launch-uncertain','interrupted')) { 'attention-required' }
            elseif ($UntilReady -and $record.TestSession.ReadyState -eq 'ready' -and $record.State -eq 'running') { 'ready' }
            elseif ($clock.Elapsed.TotalSeconds -ge $TimeoutSeconds) { 'timed-out' } else { '' }
        if ($state) {
            return [pscustomobject]@{ Id = $Id; WaitState = $state; TimedOut = ($state -eq 'timed-out');
                TimeoutSeconds = $TimeoutSeconds; WaitedSeconds = $clock.Elapsed.TotalSeconds; Receipt = $record }
        }
        $remaining = $TimeoutSeconds * 1000 - $clock.Elapsed.TotalMilliseconds
        Start-Sleep -Milliseconds ([int][Math]::Max(1, [Math]::Min(200, $remaining)))
    }
}
function Show-NativeDevelopmentHelp {
    Write-Host @'
Usage: basaltw desktop develop COMMAND [OPTIONS]

  doctor --project PATH [--runtime VERSION]  Discover project tools and checkout state
  exec --project PATH [OPTIONS] -- EXE ARGV...  Run an explicit executable
  node NPM_SCRIPT --project PATH [OPTIONS] [-- NPM_ARGS...]
  editor|run|import --project PATH [OPTIONS]  Use the selected Godot executable
  list [--project PATH] [--since ISO_TIME] [--until ISO_TIME]  Find saved job IDs
  prune [--older-than DAYS] [--project PATH] [--apply]  Remove finished task records
  status|logs|cancel TASK_ID               Inspect output or request cancellation
  wait TASK_ID [--timeout SECONDS]         Wait up to 60 seconds by default (1-86400)
  ready TASK_ID [--timeout SECONDS]        Wait for a live test session's readiness
  diagnose TASK_ID [--tree | --member PID:FILETIME]  Retain identity/resource evidence

Task options: --timeout SECONDS, --env NAME=VALUE, --msvc, --dry-run.
Child diagnostics (exec/node/run): --track-children (sampled, partial coverage).
Test sessions (exec/node/run): --test-session [--ready-timeout SECONDS (1-300)].
Project must use BASALTWATER_TEST_PROFILE and atomically write a JSON Token from
BASALTWATER_TEST_READY_TOKEN to BASALTWATER_TEST_READY_FILE after readiness.
Evidence/logs remain in the task directory. Conflicting supervised project tasks
are blocked until cleanup settles. Use status/logs/wait/cancel with the same ID.
Node and doctor accept --runtime VERSION; otherwise .node-version/.nvmrc selects an
already installed fnm runtime and its npm. NPM_SCRIPT names package.json scripts,
not a JavaScript file. exec uses its requested executable without selecting Node.

Examples:
  basaltw desktop develop node build --project F:\Repos\game -- --verbose
  basaltw desktop develop exec --project F:\Repos\game -- node.exe script.js
  basaltw desktop develop wait TASK_ID --timeout 120

Commands emit a JSON result by default and accept --json. Submit, status,
logs, ready and wait return job.id. List returns tasks[].job.id, using saved
state from the 500 newest tasks and showing up to 50 matches. Use status for a
current observation. Creation times require a time zone.
Prune previews records, logs and artifacts of tasks that finished more than 30
days ago (1-3650 with --older-than). Add --apply to delete them permanently.
For a removed project, use its original absolute local path with list or prune.
Exit: 0 for completed success, 1 for task failure or attention required,
124 for caller wait timeout. Wait timeout/Ctrl+C does not cancel the task.
Task timeout remains distinct in Receipt.State. Use logs separately for output.
'@
}
function Assert-NativeDevelopmentIdle {
    if(Test-Path -LiteralPath (Join-Path $env:LOCALAPPDATA 'Basaltwater\desktop\workers\active.json')){
        . (Join-Path $PSScriptRoot 'Desktop.Common.ps1')
        Assert-NativeWarmIdle
    }
    if (Test-Path -LiteralPath (Join-Path $env:LOCALAPPDATA 'Basaltwater\desktop\leases\active.json')) {
        . (Join-Path $PSScriptRoot 'Desktop.Common.ps1')
        Assert-NativeHeldIdle
    }
    $root = Get-DevelopmentRoot
    if (-not (Test-Path -LiteralPath $root)) { return }
    foreach ($directory in Get-ChildItem -LiteralPath $root -Directory) {
        if ($directory.Name -notmatch '^[a-f0-9]{32}$') { throw 'Unexpected development state directory; inspect before setup/reboot.' }
        $record = Get-DevelopmentStatus $directory.Name
        if (-not $record.CompletedUtc -and $record.State -eq 'interrupted') {
            $record = Complete-AbandonedDevelopmentTask $record.Id
        }
        if (-not $record.CompletedUtc) { throw "Development task $($record.Id) is $($record.State). Use basaltw desktop develop status/logs/cancel $($record.Id); cleanup must settle before setup/reboot." }
    }
}
function Resolve-DevelopmentExecutable([string]$Name) {
    $command = Get-Command $Name -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $command) { throw "Executable '$Name' is unavailable in the provider PATH. Install it explicitly and restart the provider shell." }
    if ([IO.Path]::GetExtension($command.Source) -in @('.cmd', '.bat')) {
        throw 'Batch launchers are not literal executable argv. Use exec -- pwsh.exe -File SCRIPT.ps1, or node NPM_SCRIPT for package scripts.'
    }
    return $command.Source
}
function Resolve-DevelopmentNode([string]$Project, [string]$Runtime) {
    $pins = @()
    $pattern = '\Av?([0-9]+(?:\.[0-9]+){0,2})\z'
    foreach ($name in @('.node-version', '.nvmrc')) {
        $path = Join-Path $Project $name
        if (-not (Test-Path -LiteralPath $path -PathType Leaf)) { continue }
        if ((Get-Item -LiteralPath $path -Force).Length -gt 4KB -or
            [IO.File]::ReadAllText($path).Trim() -cnotmatch $pattern) {
            throw "$name must contain a numeric Node version such as 22 or v22.9.0. Empty pins, aliases and ranges are unsupported."
        }
        $pins += $Matches[1]
    }
    if (@($pins | Select-Object -Unique).Count -gt 1) { throw 'Conflicting .node-version/.nvmrc pins; align the project pins.' }
    if (-not $Runtime -and $pins.Count) { $Runtime = $pins[0] }
    if ($Runtime -cnotmatch $pattern) { throw 'Node requires a numeric project pin or --runtime VERSION and an explicitly installed fnm runtime; aliases/ranges are unsupported.' }
    $Runtime = $Matches[1]
    if ($pins.Count -and $Runtime -ne $pins[0] -and -not $Runtime.StartsWith($pins[0] + '.')) { throw '--runtime conflicts with the project Node pin.' }
    $fnmRoot = if ($env:FNM_DIR) { $env:FNM_DIR } else { Join-Path $env:APPDATA 'fnm' }
    $versions = Join-Path $fnmRoot 'node-versions'
    $candidates = @(Get-ChildItem -LiteralPath $versions -Directory -ErrorAction SilentlyContinue | Where-Object {
        $_.Name -match '^v\d+\.\d+\.\d+$' -and ($_.Name.Substring(1) -eq $Runtime -or $_.Name.Substring(1).StartsWith($Runtime + '.'))
    } | Sort-Object { [version]$_.Name.Substring(1) } -Descending)
    foreach ($candidate in $candidates) {
        $node = Join-Path $candidate.FullName 'installation\node.exe'
        if (Test-Path -LiteralPath $node -PathType Leaf) { return $node }
    }
    throw "Node $Runtime is not installed under fnm ($versions). Install the reviewed runtime explicitly with fnm install $Runtime, then retry. System Node is never substituted."
}
function Read-DevelopmentPackage([string]$Path, [string]$Label) {
    try {
        Assert-DevelopmentPath $Path
        if ((Get-Item -LiteralPath $Path -Force -ErrorAction Stop).Length -gt 4MB) { throw 'Oversized package' }
        $json = [IO.File]::ReadAllText($Path)
        if ($json -notmatch '\A\s*\{') { throw 'Expected an object' }
        return ConvertFrom-Json -InputObject $json -ErrorAction Stop
    } catch {
        # JSON parser errors can include project contents.
        throw "Cannot read $Label package.json. Check for a local JSON object of at most 4 MiB."
    }
}
function Resolve-DevelopmentNpm([string]$Project, [string]$Node, [string]$ScriptName = '') {
    $package = Read-DevelopmentPackage (Join-Path $Project 'package.json') 'project'
    if ($ScriptName) {
        $scripts = $package.PSObject.Properties['scripts']
        $entry = if ($scripts -and $scripts.Value -is [pscustomobject]) { $scripts.Value.PSObject.Properties[$ScriptName] }
        if (-not $entry -or $entry.Name -cne $ScriptName -or $entry.Value -isnot [string]) {
            throw "package.json has no script '$ScriptName'."
        }
    }
    $pin = $package.PSObject.Properties['packageManager']
    if ($pin -and ($pin.Value -isnot [string] -or $pin.Value -cnotmatch '\Anpm@[0-9]+\.[0-9]+\.[0-9]+\z')) {
        throw 'Only installed runtime npm is supported. Use exec with an explicitly provisioned matching package manager for this project.'
    }
    $root = Join-Path (Split-Path -Parent $Node) 'node_modules\npm'
    $npm = Join-Path $root 'bin\npm-cli.js'
    if (-not (Test-Path -LiteralPath $npm -PathType Leaf)) { throw 'Selected fnm runtime lacks npm-cli.js. Repair that runtime explicitly.' }
    if ($pin) {
        $metadata = Read-DevelopmentPackage (Join-Path $root 'package.json') 'runtime npm'
        $version = $metadata.PSObject.Properties['version']
        if (-not $version -or $version.Value -isnot [string] -or $pin.Value -cne ('npm@' + $version.Value)) {
            throw 'Project packageManager pin does not match selected runtime npm. Provision the pinned manager explicitly.'
        }
    }
    return $npm
}
function Get-DevelopmentTrustedGit {
    # Do not resolve Git from a project-controlled PATH/current directory.
    foreach ($root in @([Environment]::GetFolderPath('ProgramFiles'), [Environment]::GetFolderPath('ProgramFilesX86'))) {
        if (-not $root) { continue }
        $path = Join-Path $root 'Git\cmd\git.exe'
        try {
            Assert-DevelopmentPath $path
            if (Test-Path -LiteralPath $path -PathType Leaf) { return $path }
        } catch { }
    }
    return ''
}
function Get-DevelopmentPowerShellPresence {
    if ($PSVersionTable.PSVersion.Major -ge 7) { return Join-Path $PSHOME 'pwsh.exe' }
    $candidates = @()
    if ($env:ProgramFiles) { $candidates += Join-Path $env:ProgramFiles 'PowerShell\7\pwsh.exe' }
    $candidates += @(Get-Command pwsh.exe -CommandType Application -ErrorAction SilentlyContinue | ForEach-Object Source)
    foreach ($path in $candidates) { if (Test-Path -LiteralPath $path -PathType Leaf) { return $path } }
    return ''
}
function Invoke-DevelopmentGit([string]$Git, [string]$Project, [string]$Arguments, [switch]$AnyOutput) {
    $info = [Diagnostics.ProcessStartInfo]::new()
    $info.FileName = $Git; $info.UseShellExecute = $false; $info.CreateNoWindow = $true
    $info.WorkingDirectory = $Project
    $info.RedirectStandardOutput = $true; $info.RedirectStandardError = $true
    $info.Arguments = '-c core.fsmonitor=false -c core.hooksPath=NUL -c core.untrackedCache=false ' + $Arguments
    foreach ($key in @($info.EnvironmentVariables.Keys)) {
        if ($key -like 'GIT_*') { $info.EnvironmentVariables.Remove($key) }
    }
    $info.EnvironmentVariables['GIT_CONFIG_NOSYSTEM'] = '1'
    $info.EnvironmentVariables['GIT_CONFIG_GLOBAL'] = 'NUL'
    $info.EnvironmentVariables['GIT_OPTIONAL_LOCKS'] = '0'
    $info.EnvironmentVariables['GIT_TERMINAL_PROMPT'] = '0'
    $process = [Diagnostics.Process]::Start($info)
    try {
        # Hashes/config keys fit this bound. For untracked discovery, any output
        # proves dirtiness; stop the owned query without retaining file names.
        $buffer = New-Object char[] 8192
        $output = $process.StandardOutput.ReadBlockAsync($buffer, 0, $buffer.Length)
        $errors = $process.StandardError.BaseStream.CopyToAsync([IO.Stream]::Null)
        if (-not $output.Wait(5000)) { throw 'Git metadata query timed out' }
        $count = $output.Result
        if ($AnyOutput -and $count -gt 0) {
            return [pscustomobject]@{ ExitCode = $null; Output = ''; HasOutput = $true }
        }
        if ($count -eq $buffer.Length) { throw 'Git metadata output exceeded its bound' }
        if (-not $process.WaitForExit(1000) -or -not $errors.Wait(1000)) { throw 'Git metadata output did not settle' }
        return [pscustomobject]@{ ExitCode = $process.ExitCode; Output = [string]::new($buffer, 0, $count).Trim(); HasOutput = ($count -gt 0) }
    } finally {
        try { Stop-DevelopmentProcess $null $process $true @() 'Git metadata process cleanup could not be confirmed' }
        finally { $process.Dispose() }
    }
}
function Get-DevelopmentCheckout([string]$Project, [string]$Git) {
    $result = [pscustomobject]@{ State = 'unknown'; Revision = $null; Dirty = $null;
        TrackedDirty = $null; Untracked = $null; DirtyScope = 'tracked and untracked files; submodule contents excluded' }
    if (-not $Git) { return $result }
    try {
        $inside = Invoke-DevelopmentGit $Git $Project 'rev-parse --is-inside-work-tree'
        if ($inside.ExitCode -ne 0) {
            # A missing .git ancestor establishes nongit; corrupt metadata stays unknown.
            $cursor = $Project
            while ($cursor) {
                if (Test-Path -LiteralPath (Join-Path $cursor '.git')) { return $result }
                $cursor = Split-Path -Parent $cursor
            }
            $result.State = 'nongit'; return $result
        }
        if ($inside.Output -ne 'true') { return $result }
        # Diff can invoke repository clean/process filters even with --no-ext-diff.
        # Disable every declared filter before touching working files.
        $filters = Invoke-DevelopmentGit $Git $Project 'config --name-only --get-regexp ^filter\.'
        if ($filters.ExitCode -notin @(0,1)) { return $result }
        $disable = ''
        foreach ($key in @($filters.Output -split '\r?\n' | Where-Object { $_ })) {
            if ($key -notmatch '\Afilter\.([A-Za-z0-9_.-]+)\.(clean|smudge|process|required)\z') { return $result }
            $name = $Matches[1]
            $disable += " -c filter.$name.clean= -c filter.$name.process= -c filter.$name.required=false"
        }
        $head = Invoke-DevelopmentGit $Git $Project 'rev-parse --verify HEAD'
        $dirty = Invoke-DevelopmentGit $Git $Project ($disable + ' diff --no-ext-diff --no-textconv --ignore-submodules=all --quiet HEAD --')
        $untracked = Invoke-DevelopmentGit $Git $Project 'ls-files --others --exclude-standard --directory -z' -AnyOutput
        if ($head.ExitCode -eq 0 -and $head.Output -match '\A[0-9a-f]{40,64}\z') { $result.Revision = $head.Output }
        if ($dirty.ExitCode -in @(0,1)) { $result.TrackedDirty = $dirty.ExitCode -eq 1 }
        if ($untracked.HasOutput) { $result.Untracked = $true }
        elseif ($untracked.ExitCode -eq 0) { $result.Untracked = $false }
        if ($result.TrackedDirty -eq $true -or $result.Untracked -eq $true) { $result.Dirty = $true }
        elseif ($null -ne $result.TrackedDirty -and $null -ne $result.Untracked) { $result.Dirty = $false }
        if ($result.Revision -and $null -ne $result.Dirty) { $result.State = 'available' }
    } catch { } # Discovery is honest about unavailable or unreadable metadata.
    return $result
}
function New-DevelopmentPlan([string[]]$Arguments) {
    if (-not $Arguments.Count) { throw 'Run basaltw desktop develop --help for commands and examples.' }
    $verb = $Arguments[0]
    if ($verb -notin @('doctor','exec','node','editor','run','import')) { throw "Unknown development command '$verb'. Run basaltw desktop develop --help." }
    $project = ''; $runtime = ''; $msvc = $false; $plan = $false; $timeout = 3600
    $testSession = $false; $readyTimeout = 30; $readySelected = $false; $trackChildren = $false
    $environment = @{}; $literal = @(); $scriptName = ''
    for ($i = 1; $i -lt $Arguments.Count; $i++) {
        $arg = $Arguments[$i]
        if ($arg -eq '--') { $literal = @($Arguments | Select-Object -Skip ($i + 1)); break }
        switch ($arg) {
            '--json' { }
            '--msvc' { $msvc = $true }
            '--test-session' { $testSession = $true }
            '--track-children' { $trackChildren = $true }
            { $_ -in @('--dry-run','--plan') } { $plan = $true }
            { $_ -in @('--project','--runtime','--timeout','--env','--ready-timeout') } {
                if (++$i -ge $Arguments.Count) { throw "Missing value for $arg" }
                $value = $Arguments[$i]
                switch ($arg) {
                    '--project' { $project = $value }
                    '--runtime' {
                        if ($verb -notin @('node','doctor')) { throw '--runtime requires node or doctor.' }
                        if (-not $value -or $value -like '--*') { throw 'Missing value for --runtime' }
                        $runtime = $value
                    }
                    '--ready-timeout' {
                        if ($value -notmatch '\A\d{1,3}\z' -or [int]$value -lt 1 -or [int]$value -gt 300) { throw 'Readiness timeout must be 1-300 seconds.' }
                        $readyTimeout = [int]$value; $readySelected = $true
                    }
                    '--timeout' { if ($value -notmatch '^\d+$' -or [long]$value -lt 1 -or [long]$value -gt 86400) { throw 'Timeout must be 1-86400 seconds.' }; $timeout = [int]$value }
                    '--env' {
                        if ($value -notmatch '^([A-Za-z_][A-Za-z0-9_]*)=(.*)$') { throw 'Use --env NAME=VALUE.' }
                        if ($Matches[1] -eq 'LOCALAPPDATA') { throw 'LOCALAPPDATA identifies the task store and cannot be overridden.' }
                        if ($Matches[1] -like 'BASALTWATER_TEST_*') { throw 'BASALTWATER_TEST_* names are reserved for test sessions.' }
                        $environment[$Matches[1]] = $Matches[2]
                    }
                }
            }
            default { if ($verb -eq 'node' -and -not $scriptName -and $arg -notlike '--*') { $scriptName = $arg } else { throw "Unexpected option '$arg'; put literal arguments after --." } }
        }
    }
    if ($trackChildren -and $verb -notin @('exec','node','run')) { throw '--track-children requires exec/node/run' }
    if (($testSession -and $verb -notin @('exec','node','run')) -or ($readySelected -and -not $testSession)) {
        throw 'Use --test-session with exec/node/run; --ready-timeout requires --test-session.'
    }
    $project = Resolve-DevelopmentProject $project
    $exe = ''; $argv = @(); $node = ''
    switch ($verb) {
        'exec' {
            if (-not $literal.Count) { throw 'exec requires -- EXECUTABLE [literal arguments].' }
            # cl/link are supplied by the supported VS environment only inside the child.
            $exe = if ($msvc -and $literal[0] -match '^[A-Za-z0-9_.+-]+\.exe$') { $literal[0] } else { Resolve-DevelopmentExecutable $literal[0] }
            $argv = @($literal | Select-Object -Skip 1)
        }
        'node' {
            if (-not $scriptName) { throw 'node requires a package script name before --project.' }
            $node = Resolve-DevelopmentNode $project $runtime
            $npm = Resolve-DevelopmentNpm $project $node $scriptName
            $exe = $node; $argv = @($npm, 'run', $scriptName, '--') + $literal
            $environment['PATH'] = (Split-Path -Parent $node) + ';' + $(if ($environment.ContainsKey('PATH')) { $environment['PATH'] } else { $env:PATH })
        }
        { $_ -in @('editor','run','import') } {
            if (-not (Test-Path -LiteralPath (Join-Path $project 'project.godot') -PathType Leaf)) { throw 'Godot project.godot is missing.' }
            $godot = if ($env:GODOT_BIN) { $env:GODOT_BIN } elseif ($env:BASALTWATER_GODOT_EXE) { $env:BASALTWATER_GODOT_EXE } else { 'godot.exe' }
            $exe = Resolve-DevelopmentExecutable $godot
            $argv = @('--path', $project)
            if ($verb -eq 'editor') { $argv += '--editor' }
            if ($verb -eq 'import') { $argv += @('--headless','--editor','--import') }
            $argv += $literal
        }
    }
    [pscustomobject]@{ Verb = $verb; Project = $project; Runtime = $runtime; Executable = $exe; Argv = @($argv); Environment = $environment;
        Msvc = $msvc; TimeoutSeconds = $timeout; Plan = $plan; Node = $node; TestSession = $testSession; ReadyTimeoutSeconds = $readyTimeout; TrackChildren = $trackChildren }
}
function Initialize-DevelopmentDirectory([string]$Directory) {
    Assert-DevelopmentPath $Directory
    New-Item -ItemType Directory -Path $Directory -Force | Out-Null
    # Provider environments can contain credentials. Do not inherit broad profile ACLs.
    $acl = [Security.AccessControl.DirectorySecurity]::new()
    $sid = [Security.Principal.SecurityIdentifier]::new((Get-DevelopmentSid))
    $acl.SetOwner($sid); $acl.SetAccessRuleProtection($true, $false)
    $acl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new($sid, 'FullControl', 'ContainerInherit,ObjectInherit', 'None', 'Allow'))
    Set-Acl -LiteralPath $Directory -AclObject $acl
}
function Start-DevelopmentScheduledTask($Record, [string]$PowerShell) {
    $worker = Join-Path $PSScriptRoot 'Invoke-DevelopmentTask.ps1'
    $code = "& '" + $worker.Replace("'", "''") + "' -TaskId '" + $Record.Id + "'"
    $encoded = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($code))
    $action = New-ScheduledTaskAction -Execute $PowerShell -Argument ('-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -EncodedCommand ' + $encoded)
    $principal = New-ScheduledTaskPrincipal -UserId $Record.OwnerSid -LogonType Interactive -RunLevel Limited
    $settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([timespan]::Zero) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
    Register-ScheduledTask -TaskName $Record.TaskName -Action $action -Principal $principal -Settings $settings | Out-Null
    Start-ScheduledTask -TaskName $Record.TaskName
}
function Enter-DevelopmentAdmission([string]$Path) {
    $clock = [Diagnostics.Stopwatch]::StartNew()
    while ($true) {
        try { return [IO.File]::Open($Path, 'OpenOrCreate', 'ReadWrite', 'None') }
        catch [IO.IOException] {
            $failure = $_.Exception.GetBaseException()
            if (($failure.HResult -band 0xffff) -notin @(32, 33)) { throw }
            $remaining = 2000 - $clock.ElapsedMilliseconds
            if ($remaining -le 0) {
                throw [IO.IOException]::new('Could not acquire the Windows task admission lock. Setup, restart, or another submission may be using it. No task was submitted.', $failure)
            }
            Start-Sleep -Milliseconds ([int][Math]::Min(50, $remaining))
        }
    }
}
function Invoke-NativeDevelopmentCli([string[]]$Arguments) {
    if (-not $Arguments.Count -or ($Arguments.Count -eq 1 -and $Arguments[0] -in @('--help','-h','help')) -or
        ($Arguments.Count -eq 2 -and $Arguments[0] -in @('doctor','exec','node','editor','run','import','list','prune','status','logs','cancel','wait','ready','diagnose') -and $Arguments[1] -in @('--help','-h'))) {
        Show-NativeDevelopmentHelp
        return
    }
    if ($Arguments[0] -eq 'list') { return Get-DevelopmentInventory $Arguments }
    if ($Arguments[0] -eq 'prune') {
        . (Join-Path $PSScriptRoot 'Development.Retention.ps1')
        return Invoke-DevelopmentPrune $Arguments
    }
    if ($Arguments[0] -in @('status','logs','cancel','wait','ready','diagnose')) {
        $Arguments = @($Arguments | Where-Object { $_ -cne '--json' })
    }
    if ($Arguments[0] -eq 'diagnose') {
        $tree = $Arguments.Count -eq 3 -and $Arguments[2] -eq '--tree'
        $member = ''
        if ($Arguments.Count -eq 4 -and $Arguments[2] -eq '--member') { $member = $Arguments[3] }
        if ($Arguments.Count -ne 2 -and -not $tree -and -not $member) { throw [ArgumentException]::new('Usage: develop diagnose TASK_ID [--tree | --member PID:FILETIME]') }
        . (Join-Path $PSScriptRoot 'Development.Diagnostics.ps1')
        return Get-DevelopmentDiagnostics $Arguments[1] -Tree:$tree -Member $member
    }
    if ($Arguments[0] -in @('wait','ready')) {
        if ($Arguments.Count -notin @(2,4) -or ($Arguments.Count -eq 4 -and
            ($Arguments[2] -ne '--timeout' -or $Arguments[3] -notmatch '\A\d{1,5}\z' -or
             [int]$Arguments[3] -lt 1 -or [int]$Arguments[3] -gt 86400))) {
            throw [ArgumentException]::new('Usage: develop wait|ready TASK_ID [--timeout SECONDS (1-86400)]')
        }
        $timeout = if ($Arguments.Count -eq 4) { [int]$Arguments[3] } else { 60 }
        return Wait-DevelopmentTask $Arguments[1] $timeout -UntilReady:($Arguments[0] -eq 'ready')
    }
    if ($Arguments.Count -and $Arguments[0] -in @('status','logs','cancel')) {
        if ($Arguments.Count -ne 2) { throw [ArgumentException]::new('Usage: develop status|logs|cancel TASK_ID. Logs return the last 64 KiB of each stream.') }
        $id = $Arguments[1]; $record = Get-DevelopmentStatus $id
        $directory = Get-DevelopmentDirectory $id
        if ($Arguments[0] -eq 'status') { return $record }
        if ($Arguments[0] -eq 'cancel') {
            if ($record.CompletedUtc) { return [pscustomobject]@{ Id = $id; State = $record.State; CancelRequested = $false } }
            $requested = $false
            $probe = $null; $admission = $null
            try {
                [IO.File]::WriteAllText((Join-Path $directory 'cancel'), 'cancel')
                $requested = $true
                $admission = [IO.File]::Open((Join-Path $env:LOCALAPPDATA 'Basaltwater\setup.lock'), 'OpenOrCreate', 'ReadWrite', 'None')
                try { $probe = [IO.File]::Open((Join-Path $directory 'guardian.lock'), 'OpenOrCreate', 'ReadWrite', 'None') }
                catch [IO.IOException] {
                    # Only a sharing/lock conflict indicates a guardian holds the lease.
                    if (($_.Exception.GetBaseException().HResult -band 0xffff) -notin @(32, 33)) { throw }
                }
                if ($probe) { $record = Complete-AbandonedDevelopmentTask $id $probe }
            } catch {
                $_.Exception.Data['job_id'] = $id
                $_.Exception.Data['job_state'] = $record.State
                if ($requested) {
                    $_.Exception.Data['stage'] = 'cleanup'
                    $_.Exception.Data['effect'] = 'partial'
                    $_.Exception.Data['cancellation'] = 'requested'
                }
                throw
            } finally {
                if ($probe) { $probe.Dispose() }
                if ($admission) { $admission.Dispose() }
            }
            return [pscustomobject]@{ Id = $id; State = $record.State; CancelRequested = $true; Message = 'Use status to confirm cleanup. Uncertain tasks block setup/reboot.' }
        }
        $logs = @{}; $tails = @{}; $artifacts = @()
        foreach ($name in @('stdout','stderr')) {
            $path = Join-Path $directory ($name + '.log'); $logs[$name] = ''
            $tails[$name] = [pscustomobject]@{ ReturnedBytes = 0; OmittedBytes = 0; Truncated = $false }
            if (Test-Path -LiteralPath $path) {
                $artifacts += @{ kind = ($name + '_log'); path = $path; media_type = 'text/plain' }
                $stream = [IO.File]::Open($path, 'Open', 'Read', 'ReadWrite')
                try {
                    $null = $stream.Seek([Math]::Max(0, $stream.Length - 65536), 'Begin')
                    $buffer = New-Object byte[] 65536
                    $count = $stream.Read($buffer, 0, $buffer.Length)
                    $logs[$name] = [Text.Encoding]::UTF8.GetString($buffer, 0, $count)
                    $omitted = [Math]::Max(0, $stream.Length - $count)
                    $tails[$name] = [pscustomobject]@{ ReturnedBytes = $count; OmittedBytes = $omitted; Truncated = ($omitted -gt 0) }
                } finally { $stream.Dispose() }
            }
        }
        $retention = if ($record.PSObject.Properties['Streams']) { $record.Streams } else { $null }
        return [pscustomobject]@{ Id = $id; State = $record.State; ExitCode = $record.ExitCode; Stdout = $logs.stdout; Stderr = $logs.stderr; MaximumBytesPerStream = 65536;
            Tails = [pscustomobject]$tails; Streams = $retention; Artifacts = $artifacts }
    }
    try { $request = New-DevelopmentPlan $Arguments }
    catch { throw [ArgumentException]::new($_.Exception.Message, $_.Exception) }
    if ($request.Verb -eq 'doctor') {
        $node = ''; $nodeError = ''
        $hasPackage = Test-Path -LiteralPath (Join-Path $request.Project 'package.json')
        try {
            $node = Resolve-DevelopmentNode $request.Project $request.Runtime
            if ($hasPackage) { $null = Resolve-DevelopmentNpm $request.Project $node }
        } catch { $nodeError = $_.Exception.Message }
        $git = Get-DevelopmentTrustedGit
        $powershell = Get-DevelopmentPowerShellPresence
        $godot = ''; $missing = @()
        if (-not $powershell) { $missing += 'Stable PowerShell 7' }
        if ($nodeError -and ($hasPackage -or $request.Runtime)) { $missing += $nodeError }
        if (Test-Path -LiteralPath (Join-Path $request.Project 'project.godot')) {
            $selection = if ($env:GODOT_BIN) { $env:GODOT_BIN } elseif ($env:BASALTWATER_GODOT_EXE) { $env:BASALTWATER_GODOT_EXE } else { 'godot.exe' }
            try { $godot = Resolve-DevelopmentExecutable $selection } catch { $missing += $_.Exception.Message }
        }
        return [pscustomobject]@{ Project = $request.Project; PowerShell = $powershell; Node = $node; NodeDiagnostic = $nodeError;
            Git = $git; Checkout = (Get-DevelopmentCheckout $request.Project $git); Godot = $godot; MissingRequirements = @($missing);
            GodotOverride = @($env:BASALTWATER_GODOT_EXE, $env:GODOT_BIN); Message = 'Read-only discovery. Use exec -- literal argv; node NPM_SCRIPT selects installed fnm/npm. Tasks return IDs for status/logs/wait/cancel. No upload credentials required.' }
    }
    $powershell = Get-NativePowerShell7
    if ($request.Plan) { return $request }
    if (-not $powershell) { throw 'Stable PowerShell 7 is required; reapply native setup' }
    $setupDirectory = Join-Path $env:LOCALAPPDATA 'Basaltwater'
    Assert-DevelopmentPath $setupDirectory
    New-Item -ItemType Directory -Path $setupDirectory -Force | Out-Null
    $admission = Enter-DevelopmentAdmission (Join-Path $setupDirectory 'setup.lock')
    try {
    Assert-DevelopmentProjectAdmission $request.Project $request.TestSession
    $id = [guid]::NewGuid().ToString('N'); $directory = Get-DevelopmentDirectory $id
    Initialize-DevelopmentDirectory $directory
    $provider = Get-Process -Id $PID
    $record = [pscustomobject]@{ Id = $id; OwnerSid = (Get-DevelopmentSid); SessionId = $provider.SessionId;
        ProviderPid = $PID; ProviderStartedUtc = $provider.StartTime.ToUniversalTime().ToString('o');
        WorkerPid = 0; WorkerStartedUtc = ''; ChildPid = 0; ChildStartedUtc = '';
        CreatedUtc = [DateTime]::UtcNow.ToString('o'); Boot = (Get-DevelopmentBoot); CompletedUtc = $null; State = 'queued'; ExitCode = $null;
        ExecutionStartedUtc = $null; ExecutionEndedUtc = $null; ElapsedSeconds = $null; Streams = $null; StreamLimitBytes = 4MB;
        Project = $request.Project; TestSession = $null; TrackChildren = $request.TrackChildren;
        TaskName = ('Basaltwater Development ' + $id); Message = 'Use develop status/logs/cancel TASKID.' }
    $provider.Dispose()
    $snapshot = @{}
    foreach ($entry in [Environment]::GetEnvironmentVariables('Process').GetEnumerator()) {
        if ($entry.Key -notlike 'BASALTWATER_TEST_*') { $snapshot[$entry.Key] = $entry.Value }
    }
    foreach ($key in $request.Environment.Keys) { $snapshot[$key] = $request.Environment[$key] }
    $request.Environment = $snapshot
    $request | Add-Member NoteProperty PowerShell $powershell
    if ($request.TestSession) {
        $record.TestSession = New-DevelopmentSession $id $request.ReadyTimeoutSeconds
        Write-DevelopmentJson (Join-Path $directory 'receipt.json') $record
        try {
            Initialize-DevelopmentSession $record $request
            Write-DevelopmentJson (Join-Path $directory 'request.json') $request
            Write-DevelopmentJson (Join-Path $directory 'receipt.json') $record
        }
        catch {
            $record.Message = 'Test session preparation failed: ' + $_.Exception.Message
            $record.State = 'failed'
            try { Remove-DevelopmentRequest $directory; Remove-DevelopmentSessionProfile $record; $record.CompletedUtc = [DateTime]::UtcNow.ToString('o') }
            catch { $record.State = 'cleanup-uncertain'; $record.Message += '; profile cleanup unconfirmed: ' + $_.Exception.Message }
            Write-DevelopmentJson (Join-Path $directory 'receipt.json') $record
            $failure = [InvalidOperationException]::new("Test session preparation failed. Inspect status/logs $id before retrying.")
            $failure.Data['job_id'] = $id
            $failure.Data['stage'] = 'prepare'
            throw $failure
        }
    }
    else {
        Write-DevelopmentJson (Join-Path $directory 'request.json') $request
        Write-DevelopmentJson (Join-Path $directory 'receipt.json') $record
    }
    try { Start-DevelopmentScheduledTask $record $powershell }
    catch {
        # The guardian may already own or have completed the receipt. A stale
        # dispatcher snapshot must never overwrite its identity or completion.
        $failure = [InvalidOperationException]::new("Worker launch could not be confirmed. Inspect Task Scheduler; use status/logs/cancel $id before retrying.")
        $failure.Data['job_id'] = $id
        $failure.Data['stage'] = 'submit'
        throw $failure
    }
    return $record
    } finally { $admission.Dispose() }
}

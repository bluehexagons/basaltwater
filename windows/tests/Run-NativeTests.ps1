<# Offline native Windows suites, each in its own process. Reports every failure.
   Run-WslTests.ps1 is separate because it needs a real distribution. #>
[CmdletBinding()]
param([string[]]$Suite = @('*'),
      [ValidateRange(0, 16)][int]$Jobs = 0,
      [ValidateRange(1, 3600)][int]$TimeoutSeconds = 900)
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

$repo = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..\..')).Path
# These use .NET APIs that Windows PowerShell 5.1 lacks. All others run in 5.1.
$modern = @('ProcessAudio', 'Webhook')
# Start the longest suites first so that they do not extend the end of a parallel run.
$longest = @('DevelopmentProcess', 'AgentWorkstation', 'Bootstrap', 'WarmWorker', 'Cli', 'WorkstationHealth')

function Get-DefaultJobCount {
    $system = Get-CimInstance Win32_OperatingSystem -ErrorAction Stop
    # Both values are in KiB. Small hosts stay serial.
    if ([Environment]::ProcessorCount -le 4 -or $system.TotalVisibleMemorySize -le 8MB) { return 1 }
    $limit = [Math]::Min([Math]::Floor([Environment]::ProcessorCount / 3), [Math]::Floor($system.FreePhysicalMemory / 2MB))
    return [int][Math]::Max(1, [Math]::Min(6, $limit))
}

function Start-Suite([string]$Name) {
    $info = New-Object Diagnostics.ProcessStartInfo
    $info.FileName = if ($Name -in $modern) { 'pwsh.exe' } else { Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe' }
    $info.Arguments = '-NoProfile -NonInteractive -ExecutionPolicy Bypass -File "' + (Join-Path $PSScriptRoot "Run-${Name}Tests.ps1") + '"'
    $info.WorkingDirectory = $repo
    $info.UseShellExecute = $false; $info.CreateNoWindow = $true
    $info.RedirectStandardOutput = $true; $info.RedirectStandardError = $true
    # Each shell rebuilds its own module path. One inherited from the other breaks imports.
    $info.EnvironmentVariables.Remove('PSModulePath')
    $log = Join-Path $logs "$Name.log"
    $entry = [pscustomobject]@{ Name = $Name; Process = $null; Clock = [Diagnostics.Stopwatch]::StartNew()
        Exited = $null; Logs = @($log, "$log.err"); Streams = @(); Copies = @(); Failure = '' }
    $entry.Process = [Diagnostics.Process]::Start($info)
    $entry.Streams = @($entry.Logs | ForEach-Object { [IO.File]::Open($_, 'Create', 'Write', 'Read') })
    $entry.Copies = @($entry.Process.StandardOutput.BaseStream.CopyToAsync($entry.Streams[0]),
        $entry.Process.StandardError.BaseStream.CopyToAsync($entry.Streams[1]))
    return $entry
}

function Stop-SuiteTree($Entry) {
    if ($Entry.Process.HasExited) { return }
    $ErrorActionPreference = 'Continue'
    & (Join-Path $env:SystemRoot 'System32\taskkill.exe') /PID $Entry.Process.Id /T /F 2>&1 | Out-Null
    $null = $Entry.Process.WaitForExit(10000)
}

function Complete-Suite($Entry) {
    if (-not $Entry.Failure -and $Entry.Process.ExitCode -ne 0) { $Entry.Failure = "exit code $($Entry.Process.ExitCode)" }
    if (-not $Entry.Failure -and @($Entry.Copies | Where-Object { -not $_.IsCompleted }).Count) {
        $Entry.Failure = 'a leftover process kept its output open'
    }
    foreach ($stream in $Entry.Streams) { $stream.Dispose() }
    $Entry.Process.Dispose()
    Write-Host ('{0,-6} {1,-20} {2,6:N1}s  {3}' -f $(if ($Entry.Failure) { 'FAILED' } else { 'ok' }), $Entry.Name,
        $Entry.Exited.TotalSeconds, $Entry.Failure)
}

$available = @(Get-ChildItem -LiteralPath $PSScriptRoot -Filter 'Run-*Tests.ps1' -File |
    ForEach-Object { $_.BaseName -creplace '\ARun-|Tests\z', '' } | Where-Object { $_ -notin @('Native', 'Wsl') })
$selected = @(foreach ($pattern in $Suite | ForEach-Object { $_ -split ',' }) {
    $found = @($available | Where-Object { $_ -like $pattern.Trim() })
    if (-not $found.Count) { throw "Unknown suite '$pattern'. Available: $($available -join ', ')" }
    $found
}) | Select-Object -Unique
$ordered = @($longest | Where-Object { $_ -in $selected }) + @($selected | Where-Object { $_ -notin $longest })
if (@($ordered | Where-Object { $_ -in $modern }).Count -and -not (Get-Command pwsh.exe -CommandType Application -ErrorAction SilentlyContinue)) {
    throw "Install PowerShell 7 to run: $($modern -join ', ')"
}
if (-not $Jobs) { $Jobs = Get-DefaultJobCount }

$logs = Join-Path ([IO.Path]::GetTempPath()) ('basaltwater-test-logs-' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $logs | Out-Null
$pending = [Collections.Generic.Queue[string]]::new([string[]]$ordered)
$running = [Collections.Generic.List[object]]::new()
$failed = @()
$total = [Diagnostics.Stopwatch]::StartNew()
Write-Host "Running $($ordered.Count) native suites, up to $Jobs at a time. Logs: $logs"
try {
    while ($pending.Count -or $running.Count) {
        while ($pending.Count -and $running.Count -lt $Jobs) { $running.Add((Start-Suite $pending.Dequeue())) }
        foreach ($entry in $running.ToArray()) {
            if (-not $entry.Process.HasExited) {
                if ($entry.Clock.Elapsed.TotalSeconds -lt $TimeoutSeconds) { continue }
                $entry.Failure = "stopped after $TimeoutSeconds seconds"
                Stop-SuiteTree $entry
            }
            if ($null -eq $entry.Exited) { $entry.Exited = $entry.Clock.Elapsed }
            # Output normally closes at exit. A child process left behind keeps it open.
            if (@($entry.Copies | Where-Object { -not $_.IsCompleted }).Count -and
                ($entry.Clock.Elapsed - $entry.Exited).TotalSeconds -lt 10) { continue }
            $null = $running.Remove($entry)
            Complete-Suite $entry
            if ($entry.Failure) { $failed += $entry }
        }
        Start-Sleep -Milliseconds 100
    }
} finally {
    # Reached with running suites only after Ctrl+C or a runner error.
    foreach ($entry in $running) { Stop-SuiteTree $entry }
}
foreach ($entry in $failed) {
    Write-Host "`n--- $($entry.Name): $($entry.Failure)"
    foreach ($log in $entry.Logs) { Get-Content -LiteralPath $log -Tail 40 | ForEach-Object { Write-Host $_ } }
}
$summary = "$($ordered.Count) native suites in $([Math]::Round($total.Elapsed.TotalSeconds)) seconds"
if ($failed.Count) { throw "$($failed.Count) of $summary failed: $($failed.Name -join ', '). Full logs: $logs" }
Remove-Item -LiteralPath $logs -Recurse -Force
Write-Host "Native Windows qualification passed: $summary."

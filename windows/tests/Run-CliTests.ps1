<# Offline CLI/Godot checks. Only temporary files and process environment change. #>
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
function Assert-True([bool]$condition, [string]$message) { if (-not $condition) { throw $message } }
function Assert-Throws([scriptblock]$action, [string]$pattern) {
    $caught = $null
    try { & $action | Out-Null } catch { $caught = $_ }
    if (-not $caught -or $caught.Exception.Message -notmatch $pattern) { throw "Expected $pattern; received $caught" }
}
$repo = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..\..')).Path
. (Join-Path $repo 'windows\AgentWorkstation.Common.ps1')
. (Join-Path $repo 'windows\Cli.Common.ps1')
. (Join-Path $repo 'windows\Godot.Common.ps1')
$temporary = Join-Path ([IO.Path]::GetTempPath()) ('basaltwater-cli-' + [guid]::NewGuid().ToString('N'))
$savedLocal = $env:LOCALAPPDATA; $savedPath = $env:PATH
$savedGodot = $env:BASALTWATER_GODOT_EXE
$savedCapture = $env:BASALTWATER_TEST_CAPTURE; $savedExit = $env:BASALTWATER_TEST_EXIT
New-Item -ItemType Directory -Path $temporary | Out-Null
try {
    # A later .exe must not override an earlier npm .cmd shim on PATH.
    $shimDirectory = Join-Path $temporary 'first shim'
    $exeDirectory = Join-Path $temporary 'later exe'
    New-Item -ItemType Directory -Path $shimDirectory, $exeDirectory | Out-Null
    $shim = Join-Path $shimDirectory 'basaltwater-command-fixture.cmd'
    $executable = Join-Path $exeDirectory 'basaltwater-command-fixture.exe'
    Set-Content -LiteralPath $shim -Encoding ASCII -Value '@echo off', 'echo selected-shim'
    Set-Content -LiteralPath $executable -Value 'discovery-only fixture'
    Set-Content -LiteralPath (Join-Path $shimDirectory 'basaltwater-command-fixture.ps1') -Value "throw 'Must not select a policy-blocked PowerShell shim'"
    try {
        $env:PATH = $shimDirectory + ';' + $exeDirectory + ';' + $savedPath
        $selected = Get-NativeCommand 'basaltwater-command-fixture'
        Assert-True ($selected -eq $shim) 'A later executable overrode the earlier native command shim'
        Assert-True ((& $selected) -eq 'selected-shim') 'Selected command did not run through the native shim'
        $env:PATH = $exeDirectory + ';' + $shimDirectory + ';' + $savedPath
        Assert-True ((Get-NativeCommand 'basaltwater-command-fixture') -eq $executable) 'Discovery ignored executable PATH priority'
    } finally { $env:PATH = $savedPath }
    & {
        $gitRoot = Join-Path $temporary 'Git for Windows'
        New-Item -ItemType Directory -Path (Join-Path $gitRoot 'cmd'), (Join-Path $gitRoot 'bin'), (Join-Path $gitRoot 'mingw64\bin') -Force | Out-Null
        $bash = Join-Path $gitRoot 'bin\bash.exe'
        Set-Content -LiteralPath $bash -Value 'discovery fixture'
        Set-Content -LiteralPath (Join-Path $gitRoot 'git-bash.exe') -Value 'discovery fixture'
        function Get-NativeCommand($Name) { if ($Name -eq 'git') { return $script:GitFixture } }
        function Add-NativeUserPath($Directory) { $script:GitBashPaths += $Directory }
        $script:GitBashPaths = @()
        foreach ($relative in @('cmd\git.exe', 'bin\git.exe', 'mingw64\bin\git.exe')) {
            $script:GitFixture = Join-Path $gitRoot $relative
            Assert-True ((Get-NativeGitBash) -eq $bash) 'Git Bash discovery did not follow the Git for Windows installation'
        }
        Enable-NativeGitBash -Plan
        Assert-True ($script:GitBashPaths.Count -eq 0) 'Git Bash preview changed PATH'
        Enable-NativeGitBash
        Assert-True ($script:GitBashPaths.Count -eq 1 -and $script:GitBashPaths[0] -eq $gitRoot) 'Git Bash launcher was not exposed on PATH'
        Remove-Item -LiteralPath $bash
        Assert-Throws { Enable-NativeGitBash } 'Git Bash is missing'
        Assert-True ($script:GitBashPaths.Count -eq 1) 'Missing Git Bash changed PATH'
    }
    $env:LOCALAPPDATA = Join-Path $temporary ('account with spaces ' + [char]0x03bb)
    $script:Paths = @()
    function Add-NativeUserPath($directory) { $script:Paths += $directory }
    Install-NativeCli -Source $repo -Plan
    $bin = Join-Path $env:LOCALAPPDATA 'Basaltwater\bin'
    Assert-True (-not (Test-Path -LiteralPath $bin) -and $script:Paths.Count -eq 0) 'CLI plan wrote files/PATH'
    Install-NativeCli -Source $repo
    Assert-True ($script:Paths.Count -eq 1 -and $script:Paths[0] -eq $bin) 'CLI directory was not exposed on PATH'
    $launcher = Join-Path $bin 'basaltw.cmd'
    $version = & $launcher --version | Out-String
    Assert-True ($LASTEXITCODE -eq 0 -and $version -match 'Basaltwater .+native Windows') 'Installed CLI did not run from a Unicode account directory'
    $env:PATH = $bin + ';' + $env:PATH
    $version = & powershell.exe -NoProfile -ExecutionPolicy Restricted -Command 'basaltw --version; exit $LASTEXITCODE' | Out-String
    Assert-True ($LASTEXITCODE -eq 0 -and $version -match 'native Windows') 'Unqualified basaltw command was blocked by script execution policy'
    $help = & $launcher | Out-String
    Assert-True ($LASTEXITCODE -eq 0 -and $help -match 'refresh' -and $help -match '--godot') 'CLI help failed without saved state'
    foreach ($flag in @('--codex', '--claude', '--opencode', '--antigravity')) {
        Assert-True ($help.Contains($flag)) "Refresh help omitted $flag"
    }
    Assert-Throws { Invoke-NativeCli @('refresh', '--unknown') } 'Unsupported refresh option'
    Assert-Throws { Invoke-NativeCli @('refresh', '--agent-tool') } 'Missing value'
    Assert-Throws { Invoke-NativeCli @('refresh', '--agent-tool', 'claude,,codex') } 'Choose codex'
    Assert-Throws { Invoke-NativeCli @('refresh', '--notify', 'webhook') } 'Use --notify webhook'
    Assert-Throws { Invoke-NativeCli @('refresh', '--notification-level', 'unknown') } 'Choose one notification level'
    $invalid = & $launcher refresh --detach --json --agent-tool 'claude,unknown' | ConvertFrom-Json
    Assert-True ($LASTEXITCODE -eq 2 -and $invalid.issue -eq 'invalid_input' -and $invalid.effect -eq 'none') 'Invalid provider reached dispatch'
    Assert-Throws { Invoke-NativeCli @('refresh', '--storage-root') } 'Missing value'
    Assert-Throws { Invoke-NativeCli @('refresh', '--storage-root', 'C:relative') } 'absolute local'
    Assert-Throws { Invoke-NativeCli @('refresh', '--storage-drive') } 'Missing value'
    Assert-Throws { Invoke-NativeCli @('refresh', '--storage-drive', 'F:\folder') } 'one drive letter'
    Assert-Throws { Invoke-NativeCli @('refresh', '--storage-root', 'F:\root', '--storage-drive', 'G') } 'Choose one'
    Assert-Throws { Invoke-NativeCli @('refresh', '--storage-drive', 'F', '--storage-root', 'G:\root') } 'Choose one'
    Assert-Throws { Invoke-NativeCli @('refresh', '--channel', 'other') } 'Channel must'
    Assert-Throws { Invoke-NativeCli @('refresh', '--wait', '--detach') } 'Choose --wait or --detach'
    Assert-Throws { Invoke-NativeCli @('refresh', '--version', 'main', '--no-update-source') } 'Choose --version'
    Assert-Throws { Invoke-NativeCli @('refresh', '--version', "main`n") } 'Invalid release'
    Assert-Throws { Invoke-NativeCli @('agent') } 'Unsupported Windows command'
    Assert-Throws { Invoke-NativeCli @('refresh') } 'No saved native Windows setup'
    Assert-Throws { Invoke-NativeCli @('doctor', '--unknown') } 'Usage: basaltw doctor'
    # Dispatch the installed CLI against a disposable diagnostic source. This
    # proves policy bypass, JSON isolation and failure propagation without
    # probing the host or requiring the saved setup's source to be current.
    $doctorSource = Join-Path $temporary 'diagnostic source'
    New-Item -ItemType Directory -Path (Join-Path $doctorSource 'windows') -Force | Out-Null
    Set-Content -LiteralPath (Join-Path $doctorSource 'windows\Test-AgentWorkstation.ps1') -Value @'
param([switch]$Json, [switch]$Skills)
if ($Json) { @{ Healthy = $false; Skills = [bool]$Skills; Checks = @(@{ Name = 'fixture'; State = 'failed' }) } | ConvertTo-Json -Depth 4 }
exit 1
'@
    $receiptPath = Join-Path $bin 'cli-source.json'
    $receiptText = Get-Content -LiteralPath $receiptPath -Raw
    try {
        @{ Source = $doctorSource } | ConvertTo-Json | Set-Content -LiteralPath $receiptPath
        $doctor = & $launcher doctor --json | Out-String
        Assert-True ($LASTEXITCODE -eq 1 -and -not ($doctor | ConvertFrom-Json).Healthy) 'Installed doctor lost JSON or failure status'
        $doctor = & $launcher doctor --skills --json | Out-String
        Assert-True ($LASTEXITCODE -eq 1 -and ($doctor | ConvertFrom-Json).Skills) 'Installed doctor did not forward skill selection'
        Assert-Throws { Invoke-NativeCli @('doctor', '--skills', '--skills') } 'Usage: basaltw doctor'
        # Model a pwsh -> cmd -> Windows PowerShell launch with an incompatible
        # security module first on inherited PSModulePath. Never touch real modules.
        $moduleRoot = Join-Path $temporary 'incompatible modules'
        $module = Join-Path $moduleRoot 'Microsoft.PowerShell.Security'
        New-Item -ItemType Directory -Path $module -Force | Out-Null
        Set-Content -LiteralPath (Join-Path $module 'Microsoft.PowerShell.Security.psd1') -Value "@{ ModuleVersion='99.0'; RootModule='wrong.psm1'; PowerShellVersion='99.0' }"
        Set-Content -LiteralPath (Join-Path $module 'wrong.psm1') -Value "throw 'Incompatible module was loaded'"
        Set-Content -LiteralPath (Join-Path $doctorSource 'windows\Test-AgentWorkstation.ps1') -Value @'
param([switch]$Json)
$ErrorActionPreference = 'Stop'
Get-Acl -LiteralPath $PSScriptRoot | Out-Null
'{"Healthy":true}'
'@
        $savedModules = $env:PSModulePath
        try {
            $env:PSModulePath = $moduleRoot + ';' + $savedModules
            $doctor = & $launcher doctor --json | Out-String
            Assert-True ($LASTEXITCODE -eq 0 -and ($doctor | ConvertFrom-Json).Healthy) 'Batch launcher inherited incompatible PowerShell modules'
            Assert-True ($env:PSModulePath -ceq ($moduleRoot + ';' + $savedModules)) 'Batch launcher changed its parent module environment'
        } finally { $env:PSModulePath = $savedModules }
    } finally { Set-Content -LiteralPath $receiptPath -Value $receiptText -Encoding UTF8 }
    foreach ($bad in @('wait','status','cancel')) {
        $response = & $launcher desktop develop $bad invalid-id --json | Out-String
        $code = $LASTEXITCODE
        $rejected = $response | ConvertFrom-Json
        Assert-True ($code -eq 2 -and -not $rejected.ok -and $rejected.issue -eq 'invalid_input') "Wrong result for invalid development ID: $bad"
        if ($bad -eq 'cancel') { Assert-True ($rejected.effect -eq 'none') 'Invalid cancellation ID advertised unknown effects' }
    }
    $response = & $launcher desktop develop wait ('a' * 32) --timeout 0 --json | Out-String
    Assert-True ($LASTEXITCODE -eq 2 -and ($response | ConvertFrom-Json).issue -eq 'invalid_input') 'Invalid caller wait timeout was treated as a runtime failure'
    $developmentSource = Join-Path $temporary 'development CLI fixture'
    New-Item -ItemType Directory -Path (Join-Path $developmentSource 'windows') -Force | Out-Null
    foreach ($name in @('AgentWorkstation.Common.ps1','Desktop.Common.ps1')) {
        [IO.File]::WriteAllText((Join-Path $developmentSource ('windows\' + $name)), '# fixture: no system operations')
    }
    [IO.File]::WriteAllText((Join-Path $developmentSource 'windows\Development.Common.ps1'), @'
function Invoke-NativeDevelopmentCli($Arguments) {
    $receipt = [pscustomobject]@{ Id = $Arguments[1]; State = $env:BASALTWATER_TEST_TASK_STATE; ExitCode = 23 }
    if ($Arguments[0] -in @('wait','ready')) {
        return [pscustomobject]@{ Id = $Arguments[1]; WaitState = $env:BASALTWATER_TEST_WAIT_STATE;
            TimedOut = ($env:BASALTWATER_TEST_WAIT_STATE -eq 'timed-out'); Receipt = $receipt }
    }
    if ($Arguments[0] -eq 'logs') {
        return @{ Id = $Arguments[1]; State = $receipt.State; ExitCode = $receipt.ExitCode;
            Streams = @{ stdout = @{ Truncated = $true }; stderr = @{ Truncated = $false } };
            Tails = @{ stdout = @{ Truncated = $false }; stderr = @{ Truncated = $false } }; Artifacts = @() }
    }
    return $receipt
}
'@)
    $savedTaskState = $env:BASALTWATER_TEST_TASK_STATE
    $savedWaitState = $env:BASALTWATER_TEST_WAIT_STATE
    try {
        @{ Source = $developmentSource } | ConvertTo-Json | Set-Content -LiteralPath $receiptPath -Encoding UTF8
        foreach ($state in @('failed','timed-out','cancelled','cleanup-uncertain','launch-uncertain','interrupted','queued','running','complete')) {
            $env:BASALTWATER_TEST_TASK_STATE = $state
            $response = & $launcher desktop develop status fixture-id --json | Out-String
            $view = $response | ConvertFrom-Json
            Assert-True ($LASTEXITCODE -eq 0 -and $view.ok -and $view.schema_version -eq 1 -and
                $view.job.id -eq 'fixture-id' -and $view.job.native_state -eq $state) "Development CLI lost status or exit meaning: $state"
        }
        foreach ($case in @(@('completed','complete',0), @('completed','failed',1),
            @('timed-out','running',124), @('attention-required','cleanup-uncertain',1))) {
            $env:BASALTWATER_TEST_WAIT_STATE = $case[0]
            $env:BASALTWATER_TEST_TASK_STATE = $case[1]
            $response = & $launcher desktop develop wait fixture-id --timeout 1 | Out-String
            $code = $LASTEXITCODE
            $wait = $response | ConvertFrom-Json
            Assert-True ($code -eq $case[2] -and $wait.WaitState -eq $case[0] -and
                $wait.job.id -eq 'fixture-id' -and $wait.Receipt.State -eq $case[1] -and
                $wait.child_exit_code -eq 23) "Development wait lost receipt or exit meaning: $($case[0])/$($case[1])"
        }
        foreach ($case in @(@('ready','running',0), @('completed','complete',1),
            @('timed-out','running',124), @('attention-required','cleanup-uncertain',1))) {
            $env:BASALTWATER_TEST_WAIT_STATE = $case[0]
            $env:BASALTWATER_TEST_TASK_STATE = $case[1]
            $response = & $launcher desktop develop ready fixture-id --timeout 1 | Out-String
            Assert-True ($LASTEXITCODE -eq $case[2] -and ($response | ConvertFrom-Json).WaitState -eq $case[0]) 'Ready wait lost receipt or exit meaning'
        }
        $response = & $launcher desktop develop logs fixture-id --json | Out-String
        $logs = $response | ConvertFrom-Json
        Assert-True ($LASTEXITCODE -eq 0 -and $logs.ok -and $logs.job.id -eq 'fixture-id' -and
            -not $logs.output_truncated -and $logs.log_truncated -and $logs.child_exit_code -eq 23 -and
            $logs.artifacts.Count -eq 0) 'Development logs lost retention, excerpt or exit information'

        $implementation = (Join-Path $repo 'windows\Development.Common.ps1').Replace("'", "''")
        [IO.File]::WriteAllText((Join-Path $developmentSource 'windows\Development.Common.ps1'),
            ". '$implementation'`nfunction Get-DevelopmentBoot { return 'fixture-boot' }`nfunction Get-ScheduledTask { }")
        $response = & $launcher desktop develop list | Out-String
        $code = $LASTEXITCODE
        $listing = $response | ConvertFrom-Json
        Assert-True ($code -eq 0 -and $listing.ok -and $listing.tasks -is [array] -and $listing.tasks.Count -eq 0 -and
            -not $listing.truncated) 'Missing task store did not return a complete empty inventory'
        $id = 'a' * 32
        $directory = Join-Path $env:LOCALAPPDATA "Basaltwater\development\$id"
        New-Item -ItemType Directory -Path $directory -Force | Out-Null
        $queued = @{ Id = $id; OwnerSid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value;
            TaskName = "Basaltwater Development $id"; State = 'queued'; WorkerPid = 0; Boot = 'fixture-boot';
            CreatedUtc = [DateTime]::UtcNow.ToString('o'); CompletedUtc = $null }
        [IO.File]::WriteAllText((Join-Path $directory 'receipt.json'), ($queued | ConvertTo-Json))
        $admission = [IO.File]::Open((Join-Path $env:LOCALAPPDATA 'Basaltwater\setup.lock'), 'OpenOrCreate', 'ReadWrite', 'None')
        try {
            $response = & $launcher desktop develop cancel $id --json | Out-String
            $code = $LASTEXITCODE
            $cancel = $response | ConvertFrom-Json
            Assert-True ($code -eq 1 -and -not $cancel.ok -and $cancel.job.id -eq $id -and
                $cancel.job.state -eq 'queued' -and $cancel.stage -eq 'cleanup' -and $cancel.effect -eq 'partial' -and
                $cancel.cancellation -eq 'requested') 'Cancellation discarded the saved request or its job handle'
            Assert-True ([IO.File]::ReadAllText((Join-Path $directory 'cancel')) -eq 'cancel') 'Cancellation request was not retained'
        } finally { $admission.Dispose() }
        $response = & $launcher desktop develop status $cancel.job.id --json | Out-String
        Assert-True ($LASTEXITCODE -eq 0 -and ($response | ConvertFrom-Json).job.id -eq $id) 'Cancellation handle could not be used with status'

        $taskRoot = Split-Path -Parent $directory
        $project = Join-Path $temporary 'inventory project'
        New-Item -ItemType Directory -Path $project, (Join-Path $taskRoot ('b' * 32)) | Out-Null
        $receipt = @{ OwnerSid = $queued.OwnerSid; State = 'complete'; Project = $project;
            CreatedUtc = '2026-01-01T12:00:00Z'; CompletedUtc = '2026-01-01T12:00:01Z'; PrivateField = 'do-not-return' }
        foreach ($index in 1..51) {
            $taskId = '{0:x32}' -f $index
            $taskDirectory = Join-Path $taskRoot $taskId
            New-Item -ItemType Directory -Path $taskDirectory | Out-Null
            $receipt.Id = $taskId; $receipt.TaskName = "Basaltwater Development $taskId"
            [IO.File]::WriteAllText((Join-Path $taskDirectory 'receipt.json'), ($receipt | ConvertTo-Json))
        }
        $receipt.Id = 'c' * 32; $receipt.TaskName = "Basaltwater Development $($receipt.Id)"; $receipt.OwnerSid = 'S-1-0-0'
        $foreignDirectory = Join-Path $taskRoot $receipt.Id
        New-Item -ItemType Directory -Path $foreignDirectory | Out-Null
        [IO.File]::WriteAllText((Join-Path $foreignDirectory 'receipt.json'), ($receipt | ConvertTo-Json))
        $response = & $launcher desktop develop list --project $project --since '2026-01-01T07:00:00-05:00' --until '2026-01-01T12:00:00Z' --json | Out-String
        $code = $LASTEXITCODE
        $listing = $response | ConvertFrom-Json
        Assert-True ($code -eq 0 -and $listing.schema_version -eq 1 -and $listing.ok -and $listing.tasks.Count -eq 50 -and
            $listing.truncated -and $listing.matches_truncated -and $listing.output_truncated -and -not $listing.scan_truncated -and
            $listing.records_skipped -eq 3 -and $listing.tasks[0].job.id -eq ('{0:x32}' -f 51) -and
            $listing.tasks[0].job.state -eq 'succeeded' -and $response -notmatch 'do-not-return') 'Inventory lost a bounded match, its handle, or coverage information'
        $response = & $launcher desktop develop status $listing.tasks[0].job.id --json | Out-String
        Assert-True ($LASTEXITCODE -eq 0 -and ($response | ConvertFrom-Json).job.id -eq $listing.tasks[0].job.id) 'Inventory handle could not be used with status'
        # Directory names are random, so the receipt bound has to follow age.
        & {
            . (Join-Path $repo 'windows\Development.Common.ps1')
            $script:InventoryReads = @()
            function Get-DevelopmentRoot { return $taskRoot }
            function Get-ChildItem {
                foreach ($index in 1..600) {
                    [pscustomobject]@{ Name = '{0:x32}' -f $index; FullName = "C:\fixture\$index"; CreationTimeUtc = [DateTime]::new(2026, 1, 1).AddMinutes(($index * 7) % 601) }
                }
                [pscustomobject]@{ Name = 'unrelated'; FullName = 'C:\fixture\unrelated'; CreationTimeUtc = [DateTime]::MaxValue }
            }
            function Get-DevelopmentRecord([string]$Id) {
                $script:InventoryReads += $Id
                $created = [DateTime]::new(2026, 1, 1).AddMinutes(([Convert]::ToInt32($Id, 16) * 7) % 601)
                return [pscustomobject]@{ State = 'complete'; Project = $project; CreatedUtc = $created.ToString('yyyy-MM-ddTHH:mm:ssZ') }
            }
            $ranked = Get-DevelopmentInventory @('list')
            $oldest = [DateTime]::new(2026, 1, 1).AddMinutes(101)
            Assert-True ($ranked.scan_truncated -and $script:InventoryReads.Count -eq 500 -and $ranked.tasks.Count -eq 50 -and
                $ranked.records_skipped -eq 0 -and $ranked.tasks[0].created_at -like '2026-01-01T10:00:00*' -and
                @($script:InventoryReads | Where-Object { [DateTime]::new(2026, 1, 1).AddMinutes(([Convert]::ToInt32($_, 16) * 7) % 601) -lt $oldest }).Count -eq 0) `
                'Receipt bound dropped newer tasks'
        }
        Remove-Item -LiteralPath $project
        $response = & $launcher desktop develop list --project ($project + '/') --json | Out-String
        $historical = $response | ConvertFrom-Json
        Assert-True ($LASTEXITCODE -eq 0 -and $historical.ok -and
            ($historical.tasks.job.id -join ',') -eq ($listing.tasks.job.id -join ',')) 'Removed project path lost its historical job handles'
        $response = & $launcher desktop develop doctor --project $project --json | Out-String
        Assert-True ($LASTEXITCODE -eq 2 -and ($response | ConvertFrom-Json).issue -eq 'invalid_input') 'Project doctor accepted a removed project'
        $response = & $launcher desktop develop prune --project $project --json | Out-String
        $preview = $response | ConvertFrom-Json
        Assert-True ($LASTEXITCODE -eq 0 -and $preview.ok -and -not $preview.applied -and $preview.matched -eq 51 -and
            $preview.tasks.Count -eq 50 -and $preview.output_truncated -and $preview.matched_bytes -gt 0 -and $preview.records_skipped -eq 3 -and
            $preview.tasks[0].job.state -eq 'succeeded' -and $response -notmatch 'do-not-return' -and
            (Test-Path -LiteralPath (Join-Path $taskRoot $preview.tasks[0].task))) 'Prune preview changed records or lost its matches'
        $response = & $launcher desktop develop prune --project $project --apply | Out-String
        $pruned = $response | ConvertFrom-Json
        Assert-True ($LASTEXITCODE -eq 0 -and $pruned.ok -and $pruned.removed -eq 51 -and
            (@(Get-ChildItem -LiteralPath $taskRoot | ForEach-Object { $_.Name.Substring(0, 1) }) -join '') -eq 'abc') 'Prune removed an unfinished, unreadable or foreign record'
        $response = & $launcher desktop develop prune --older-than 0 --apply --json | Out-String
        $invalid = $response | ConvertFrom-Json
        Assert-True ($LASTEXITCODE -eq 2 -and $invalid.issue -eq 'invalid_input' -and $invalid.effect -eq 'none') 'Prune accepted an unsafe age'
        [IO.File]::WriteAllText($project, 'file fixture')
        $response = & $launcher desktop develop list --project $project --json | Out-String
        Assert-True ($LASTEXITCODE -eq 2 -and ($response | ConvertFrom-Json).issue -eq 'invalid_input') 'Project filter accepted an existing file'
        $response = & $launcher desktop develop list --since '2026-01-01T12:00:00' --json | Out-String
        Assert-True ($LASTEXITCODE -eq 2 -and ($response | ConvertFrom-Json).issue -eq 'invalid_input') 'Inventory accepted a timestamp without a time zone'
    } finally {
        $env:BASALTWATER_TEST_TASK_STATE = $savedTaskState
        $env:BASALTWATER_TEST_WAIT_STATE = $savedWaitState
        Set-Content -LiteralPath $receiptPath -Value $receiptText -Encoding UTF8
    }
    & {
        $manage = Join-Path $repo 'windows\Manage-Wsl.ps1'
        @{ OwnerSid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value;
            Phase = 'complete'; Distro = 'Fixture Ubuntu'; Revision = ('b' * 40) } |
            ConvertTo-Json | Set-Content -LiteralPath (Join-Path $env:LOCALAPPDATA 'Basaltwater\wsl-setup.json')
        $fixture = Join-Path $temporary 'wsl-status'
        $moduleRoot = Join-Path $fixture 'modules'
        $taskModule = Join-Path $moduleRoot 'ScheduledTasks'
        New-Item -ItemType Directory -Path $taskModule -Force | Out-Null
        Set-Content -LiteralPath (Join-Path $taskModule 'ScheduledTasks.psm1') -Value @'
function Get-ScheduledTask { return [pscustomobject]@{ State = 'FixtureReady' } }
'@
        $wsl = Join-Path $fixture 'wsl.exe'
        Add-Type -OutputAssembly $wsl -OutputType ConsoleApplication -TypeDefinition @'
using System;
public class WslInventoryFixture {
    public static int Main(string[] args) {
        if (args.Length != 2 || args[0] != "--list" || args[1] != "--verbose") return 90;
        Console.WriteLine("Fixture Ubuntu\0");
        return int.Parse(Environment.GetEnvironmentVariable("BASALTWATER_TEST_EXIT"));
    }
}
'@
        $previousPath = $env:PATH
        $previousModules = $env:PSModulePath
        $previousExit = $env:BASALTWATER_TEST_EXIT
        try {
            $env:PATH = $fixture + ';' + $previousPath
            $env:PSModulePath = $moduleRoot + ';' + $previousModules
            $selectedWsl = Get-Command wsl.exe | Select-Object -First 1
            Assert-True ($selectedWsl.Source -eq $wsl) 'WSL inventory fixture did not precede the system command'
            foreach ($inventoryExit in @(0, 23)) {
                $env:BASALTWATER_TEST_EXIT = [string]$inventoryExit
                $response = & powershell.exe -NoProfile -ExecutionPolicy Bypass -File $manage -Action status -Json | Out-String
                $code = $LASTEXITCODE
                $status = $response | ConvertFrom-Json
                Assert-True ($status.ok -eq ($inventoryExit -eq 0) -and $status.child_exit_code -eq $inventoryExit -and
                    $status.distribution_inventory_text -eq 'Fixture Ubuntu' -and $status.worker_state -eq 'FixtureReady') "WSL status lost inventory or worker information: $response"
                if ($inventoryExit) {
                    Assert-True ($code -eq 1 -and $status.issue -eq 'wsl_inventory_failed') "WSL JSON status returned exit $code and issue $($status.issue)"
                    $previous = $ErrorActionPreference
                    try {
                        $ErrorActionPreference = 'Continue'
                        $failure = & powershell.exe -NoProfile -ExecutionPolicy Bypass -File $manage -Action status 2>&1 | Out-String
                        $code = $LASTEXITCODE
                    } finally { $ErrorActionPreference = $previous }
                    Assert-True ($code -eq 1 -and $failure -match 'distribution inventory failed \(exit code 23\)') 'WSL text status swallowed an inventory failure'
                } else { Assert-True ($code -eq 0) 'WSL JSON status failed on a successful inventory' }
            }
        } finally {
            $env:PATH = $previousPath
            $env:PSModulePath = $previousModules
            $env:BASALTWATER_TEST_EXIT = $previousExit
        }
    }
    $source = Join-Path $temporary ('pinned source with spaces ' + [char]0x03bb)
    New-Item -ItemType Directory -Path $source | Out-Null
    Set-Content -LiteralPath (Join-Path $source 'install.ps1') -Encoding UTF8 -Value @'
param($Profile, [switch]$Resume, [switch]$UpdateSource, [switch]$NoUpdateSource, [switch]$NoRestartT3, [switch]$NoReboot,
      [switch]$SkipWingetUpgrade, [switch]$Plan,
      [switch]$GameDev, [switch]$ShaderTools, [switch]$Godot, [switch]$Sunshine, [switch]$NodeVersions,
      $StorageRoot, $Channel, $Version, [string[]]$AgentTool)
$PSBoundParameters | ConvertTo-Json | Set-Content -LiteralPath $env:BASALTWATER_TEST_CAPTURE -Encoding UTF8
[Console]::Error.WriteLine('fixture warning on stderr')
exit ([int]$env:BASALTWATER_TEST_EXIT)
'@
    $statePath = Join-Path $env:LOCALAPPDATA 'Basaltwater\windows-setup.json'
    $state = [pscustomobject]@{ Version = 1; Profile = 'agent_windows';
        OwnerSid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value;
        Revision = 'a' * 40; Source = $source; Phase = 'complete'; AgentTool = @('gh', 'codex');
        GameDev = $true; Godot = $true; Sunshine = $true; StorageRoot = 'F:\Basaltwater';
        ProtectedWebhook = 'must-not-print'; NotificationLevel = 'warning'; Secret = 'must-not-print' }
    [IO.File]::WriteAllText($statePath, ($state | ConvertTo-Json), [Text.UTF8Encoding]::new($false))
    $info = & $launcher info --json | Out-String
    Assert-True ($LASTEXITCODE -eq 0 -and $info -notmatch 'must-not-print') 'Info failed or disclosed arbitrary saved fields'
    $record = $info | ConvertFrom-Json
    Assert-True ($record.Revision -eq $state.Revision -and $record.Godot -and $record.Sunshine) 'Info omitted saved installation evidence'
    Assert-True ($record.WebhookConfigured -and $record.NotificationLevel -eq 'warning') 'Info omitted webhook configuration state'
    Assert-True ($record.WebhookDestinations -eq 1 -and $null -eq $record.WebhookDelivery) 'Info misrepresented a legacy setup without delivery evidence'
    $state.ProtectedWebhook = 'must-not-print,must-not-print'
    $state | Add-Member NoteProperty WebhookDelivery ([pscustomobject]@{
        State = 'attempted'; SetupOutcome = 'complete'; CompletedUtc = '2026-11-01T02:03:04+00:00'
        Results = @(
            @{ State = 'rejected'; HttpStatus = 503; Url = 'https://private.example.invalid' }
            @{ State = 'delivered'; HttpStatus = 204; Authorization = 'must-not-print' }
        )
        Secret = 'must-not-print'
    })
    [IO.File]::WriteAllText($statePath, ($state | ConvertTo-Json -Depth 6))
    $info = & $launcher info --json | Out-String
    $record = $info | ConvertFrom-Json
    Assert-True ($LASTEXITCODE -eq 0 -and $record.WebhookDestinations -eq 2 -and
        $record.WebhookDelivery.Results[0].Destination -eq 1 -and $record.WebhookDelivery.Results[0].HttpStatus -eq 503 -and
        $record.WebhookDelivery.Results[1].State -eq 'delivered' -and
        $info -notmatch 'private\.example|must-not-print') 'Info did not publish an ordered, redacted status'
    $info = & $launcher info | Out-String
    Assert-True ($LASTEXITCODE -eq 0 -and $info -match 'Destination 1: rejected \(HTTP 503\)' -and
        $info -match 'Destination 2: delivered \(HTTP 204\)' -and
        $info -notmatch 'private\.example|must-not-print') 'Text info did not publish a redacted delivery status'
    foreach ($case in @(@('certificate', 'certificate'), @('must-not-print', $null), @($null, $null))) {
        $state.WebhookDelivery.Results[0] = @{ State = 'failed'; HttpStatus = $null; Reason = $case[0] }
        if (-not $case[0]) { $state.WebhookDelivery.Results[0].Remove('Reason') }
        [IO.File]::WriteAllText($statePath, ($state | ConvertTo-Json -Depth 6))
        $info = & $launcher info --json | Out-String
        $result = ($info | ConvertFrom-Json).WebhookDelivery.Results[0]
        Assert-True ($LASTEXITCODE -eq 0 -and $result.State -eq 'failed' -and $result.Reason -eq $case[1] -and
            $info -notmatch 'must-not-print') 'Info lost a known delivery cause or published an unknown one'
    }
    $state.WebhookDelivery.Results[0].Reason = 'timeout'
    [IO.File]::WriteAllText($statePath, ($state | ConvertTo-Json -Depth 6))
    Assert-True ((& $launcher info | Out-String) -match 'Destination 1: failed \(reason: timeout\)') 'Text info hid the delivery cause'
    $state.WebhookDelivery.Results[0].State = 'must-not-print'
    [IO.File]::WriteAllText($statePath, ($state | ConvertTo-Json -Depth 6))
    $info = & $launcher info --json | Out-String
    Assert-True ($LASTEXITCODE -eq 0 -and $null -eq ($info | ConvertFrom-Json).WebhookDelivery -and
        $info -notmatch 'must-not-print') 'Info exposed unsupported delivery data or failed to show setup state'
    $env:BASALTWATER_TEST_CAPTURE = Join-Path $temporary 'forwarded.json'
    $env:BASALTWATER_TEST_EXIT = '0'
    $before = (Get-FileHash -LiteralPath $statePath).Hash
    $code = Invoke-NativeCli @('refresh', '--dry-run', '--game-dev', '--shader-tools', '--godot', '--sunshine',
        '--claude', '--antigravity', '--agent-tool', 'Claude, antigravity', '--agent-tool', 'claude',
        '--node-versions', '--storage-root', 'F:\cache with spaces & punctuation', '--channel', 'dev', '--version', 'main')
    $forwarded = Get-Content -LiteralPath $env:BASALTWATER_TEST_CAPTURE -Raw | ConvertFrom-Json
    Assert-True ($code -eq 0 -and $forwarded.Resume -and $forwarded.UpdateSource -and $forwarded.Plan -and
        $forwarded.Godot -and $forwarded.GameDev -and $forwarded.ShaderTools -and $forwarded.NodeVersions -and $forwarded.Sunshine) 'Refresh lost its saved-setup/preview/tool contract'
    Assert-True ($forwarded.StorageRoot -eq 'F:\cache with spaces & punctuation' -and
        $forwarded.Profile -eq 'agent_windows') 'Refresh changed native argument boundaries/profile'
    Assert-True ((Get-FileHash -LiteralPath $statePath).Hash -eq $before) 'CLI rewrote saved setup during preview'
    Assert-True ($forwarded.AgentTool.Count -eq 1 -and $forwarded.AgentTool[0] -ceq 'claude,antigravity') 'Preview split or lost provider selections'
    & $launcher refresh --wait --no-update-source --no-restart-t3 --no-reboot --skip-winget-upgrade | Out-Null
    $forwarded = Get-Content -LiteralPath $env:BASALTWATER_TEST_CAPTURE -Raw | ConvertFrom-Json
    Assert-True ($LASTEXITCODE -eq 0 -and $forwarded.NoUpdateSource -and $forwarded.NoRestartT3 -and $forwarded.NoReboot -and
        $forwarded.SkipWingetUpgrade -and -not $forwarded.PSObject.Properties['UpdateSource']) 'Installed refresh lost opt-outs or also requested a source update'
    $trailingRoot = 'F:\cache with spaces\'
    $code = Invoke-NativeCli @('refresh', '--dry-run', '--storage-root', $trailingRoot)
    $forwarded = Get-Content -LiteralPath $env:BASALTWATER_TEST_CAPTURE -Raw | ConvertFrom-Json
    Assert-True ($code -eq 0 -and $forwarded.StorageRoot -eq $trailingRoot.TrimEnd('\')) 'Refresh changed a storage path across native argument forwarding'
    # Exercise the actual cmd -> PowerShell -> installer argument boundary too.
    & $launcher refresh --wait --claude --antigravity --storage-root 'F:\cache with spaces & punctuation' | Out-Null
    Assert-True ($LASTEXITCODE -eq 0) 'Installed refresh launcher failed'
    $forwarded = Get-Content -LiteralPath $env:BASALTWATER_TEST_CAPTURE -Raw | ConvertFrom-Json
    Assert-True ($forwarded.StorageRoot -eq 'F:\cache with spaces & punctuation') 'Installed launcher split the storage argument'
    Assert-True ($forwarded.AgentTool[0] -ceq 'claude,antigravity') 'Installed launcher split the providers'
    # Test default following and explicit detachment without scheduling anything.
    $refreshSource = Join-Path $temporary 'refresh CLI fixture'
    New-Item -ItemType Directory -Path (Join-Path $refreshSource 'windows') -Force | Out-Null
    Copy-Item -LiteralPath (Join-Path $repo 'windows\Webhook.Common.ps1') -Destination (Join-Path $refreshSource 'windows')
    Set-Content -LiteralPath (Join-Path $refreshSource 'windows\AgentWorkstation.Common.ps1') -Value '# fixture'
    Set-Content -LiteralPath (Join-Path $refreshSource 'windows\Refresh.Common.ps1') -Value @'
function Start-NativeRefresh($Saved, $Source, $Arguments) {
    $Arguments | ConvertTo-Json | Set-Content -LiteralPath $env:BASALTWATER_TEST_CAPTURE -Encoding UTF8
    return [pscustomobject]@{ Id = 'fixture'; Status = 'queued'; StatusCommand = 'status fixture'; LogsCommand = 'logs fixture' }
}
function Watch-NativeRefresh($Id) { Write-Host 'fixture live setup output'; return 23 }
'@
    try {
        @{ Source = $refreshSource } | ConvertTo-Json | Set-Content -LiteralPath $receiptPath -Encoding UTF8
        $output = & $launcher refresh | Out-String
        Assert-True ($LASTEXITCODE -eq 23 -and $output -match 'fixture live setup output') 'Default refresh did not follow output or propagate the result'
        $output = & $launcher refresh --detach | Out-String
        Assert-True ($LASTEXITCODE -eq 0 -and $output -notmatch 'fixture live setup output' -and $output -match 'queued') 'Explicit detachment waited or lost submission status'
        $output = & (Join-Path $bin 'basaltw.exe') refresh --codex --claude --opencode --antigravity --claude --detach --json | Out-String
        $submitted = $output | ConvertFrom-Json
        Assert-True ($LASTEXITCODE -eq 0 -and $submitted.ok -and $submitted.job.id -eq 'fixture' -and
            $submitted.job.state -eq 'queued') 'Refresh machine submission lost the queued job handle'
        $forwarded = Get-Content -LiteralPath $env:BASALTWATER_TEST_CAPTURE -Raw | ConvertFrom-Json
        Assert-True (($forwarded -join ' ') -ceq '-Profile agent_windows -Resume -UpdateSource -AgentTool codex,claude,opencode,antigravity') 'Detached provider switches changed the worker arguments'
        $link = 'https://panel.example.invalid/api/v1/notifications#fixture_webhook_token_012345678901'
        $otherLink = 'https://hooks.example.invalid/setup?groups=one,two'
        $output = & (Join-Path $bin 'basaltw.exe') refresh --detach --json --notify webhook $link --notify webhook $otherLink --notification-level error | Out-String
        Assert-True ($LASTEXITCODE -eq 0 -and ($output | ConvertFrom-Json).ok -and $output -notmatch 'panel\.example|hooks\.example|fixture_webhook') 'Refresh could not submit or exposed a webhook'
        $capture = Get-Content -LiteralPath $env:BASALTWATER_TEST_CAPTURE -Raw
        $forwarded = $capture | ConvertFrom-Json
        Assert-True (($forwarded -join ' ') -match '-NotificationLevel error -ProtectedWebhook [a-f0-9]+,[a-f0-9]+\z' -and
            $capture -notmatch 'panel\.example|hooks\.example|fixture_webhook') 'Refresh lost a destination or passed a plaintext webhook to the worker'
        $output = & $launcher refresh --follow fixture | Out-String
        Assert-True ($LASTEXITCODE -eq 23 -and $output -match 'fixture live setup output') 'Existing-job follow lost output or result'
    } finally { Set-Content -LiteralPath $receiptPath -Value $receiptText -Encoding UTF8 }
    foreach ($drive in @('f', 'F:')) {
        & $launcher refresh --storage-drive $drive --dry-run | Out-Null
        Assert-True ($LASTEXITCODE -eq 0) 'Installed drive-based refresh failed'
        $forwarded = Get-Content -LiteralPath $env:BASALTWATER_TEST_CAPTURE -Raw | ConvertFrom-Json
        Assert-True ($forwarded.StorageRoot -eq 'F:\Basaltwater' -and $forwarded.Plan) 'Drive shorthand was not forwarded as the canonical root'
    }
    $env:BASALTWATER_TEST_EXIT = '23'
    & $launcher refresh --wait | Out-Null
    Assert-True ($LASTEXITCODE -eq 23) 'Installed CLI swallowed setup failure status'
    $state.OwnerSid = 'S-1-0-0'
    $state | ConvertTo-Json | Set-Content -LiteralPath $statePath -Encoding UTF8
    Assert-Throws { Invoke-NativeCli @('refresh') } 'does not match this account'


    & {
        $script:Tool = $null; $script:PackageTool = $null; $script:Installs = 0; $script:VersionExit = 0
        $script:GodotWrites = @(); $script:VersionArguments = @()
        function Get-NativeCommand { return $script:Tool }
        function Get-NativeGodotPackageCommand { return $script:PackageTool }
        function Update-NativePath { }
        function Set-NativeGodotExecutable($command) { $script:GodotWrites += $command; $env:BASALTWATER_GODOT_EXE = $command }
        function Mock-GodotVersion { $script:VersionArguments = @($args); $global:LASTEXITCODE = $script:VersionExit }
        function Mock-ReplacementGodotVersion { Mock-GodotVersion @args }
        function Invoke-NativeGodotVersion($command) {
            & $command --headless --version
            if ($LASTEXITCODE -ne 0) { throw 'Godot version check failed' }
        }
        function Ensure-WingetPackage {
            param($packageId, $label)
            Assert-True ($packageId -eq 'GodotEngine.GodotEngine') 'Godot used the wrong package'
            $script:Installs++
            if ($script:InstallWorks) { $script:PackageTool = 'Mock-GodotVersion' }
        }
        $godotLauncher = Join-Path $bin 'godot.cmd'
        $script:InstallWorks = $true
        Install-NativeGodot -Plan
        Assert-True ($script:Installs -eq 0 -and -not (Test-Path -LiteralPath $godotLauncher)) 'Godot plan installed/wrote a launcher'
        Install-NativeGodot
        Assert-True ($script:Installs -eq 1 -and (Test-Path -LiteralPath $godotLauncher) -and
            $script:GodotWrites.Count -eq 1 -and ($script:VersionArguments -join ' ') -eq '--headless --version') 'Godot portable fallback was not installed and checked headlessly'
        $script:Tool = $godotLauncher
        Install-NativeGodot
        Assert-True ($script:Installs -eq 2 -and $script:GodotWrites.Count -eq 2) 'Managed Godot launcher was not updated and reconciled'
        # The old portable package disappeared and a real PATH command replaced
        # it. Project scripts and the retained launcher must follow that tool.
        $script:PackageTool = $null
        $script:Tool = 'Mock-ReplacementGodotVersion'
        Install-NativeGodot
        Assert-True ($script:Installs -eq 3 -and $script:GodotWrites.Count -eq 3 -and
            $script:GodotWrites[-1] -eq $script:Tool -and $env:BASALTWATER_GODOT_EXE -eq $script:Tool) 'Godot refresh retained the obsolete portable executable'
        $script:VersionExit = 7
        Assert-Throws { Install-NativeGodot } 'version check failed'
        Assert-True ($script:GodotWrites.Count -eq 3) 'Failed Godot verification changed the saved executable'
        $script:VersionExit = 0; $script:Tool = $null; $script:PackageTool = $null; $script:InstallWorks = $false
        Assert-Throws { Install-NativeGodot } 'unavailable after installation'
    }
    # Real GUI-subsystem fixtures protect the PS 5.1 wait/exit-code boundary.
    $guiFailure = Join-Path $temporary 'Godot GUI failure.exe'
    Add-Type -TypeDefinition 'public class GodotFailureFixture { public static int Main() { System.Threading.Thread.Sleep(250); return 23; } }' `
        -OutputAssembly $guiFailure -OutputType WindowsApplication
    $global:LASTEXITCODE = 0
    Assert-Throws { Invoke-NativeGodotVersion $guiFailure } 'exit code 23'
    $guiHang = Join-Path $temporary 'Godot GUI timeout.exe'
    Add-Type -TypeDefinition 'public class GodotHangFixture { public static int Main() { System.Threading.Thread.Sleep(20000); return 0; } }' `
        -OutputAssembly $guiHang -OutputType WindowsApplication
    Assert-Throws { Invoke-NativeGodotVersion $guiHang -TimeoutSeconds 1 } 'version check timed out'
    # Discover the newest stable standard Godot across retained package files.
    $packages = Join-Path $env:LOCALAPPDATA 'Microsoft\WinGet\Packages'
    foreach ($package in @('GodotEngine.GodotEngine_Microsoft.Winget.Source_test', 'GodotEngine.GodotEngine.Mono_test')) {
        $directory = Join-Path $packages $package
        New-Item -ItemType Directory -Path $directory -Force | Out-Null
        Set-Content -LiteralPath (Join-Path $directory 'Godot_v4.7.2-stable_win64_console.exe') -Value 'fixture'
    }
    Assert-True ((Get-NativeGodotPackageCommand) -like '*GodotEngine.GodotEngine_Microsoft*') 'Godot package discovery chose the wrong edition'
    $standard = Join-Path $packages 'GodotEngine.GodotEngine_Microsoft.Winget.Source_test'
    foreach ($version in @('4.9-stable', '4.10-stable', '4.11-rc1')) {
        Set-Content -LiteralPath (Join-Path $standard "Godot_v${version}_win64_console.exe") -Value 'fixture'
    }
    Assert-True ((Get-NativeGodotPackageCommand) -like '*Godot_v4.10-stable_win64_console.exe') 'Godot discovery selected an older or prerelease executable'
    Write-Host 'Native CLI and Godot tests passed.'
} finally {
    $env:LOCALAPPDATA = $savedLocal; $env:PATH = $savedPath; $env:BASALTWATER_GODOT_EXE = $savedGodot
    $env:BASALTWATER_TEST_CAPTURE = $savedCapture; $env:BASALTWATER_TEST_EXIT = $savedExit
    $resolved = [IO.Path]::GetFullPath($temporary)
    $root = [IO.Path]::GetFullPath([IO.Path]::GetTempPath()).TrimEnd('\') + '\'
    if (-not $resolved.StartsWith($root, [StringComparison]::OrdinalIgnoreCase)) { throw 'Unsafe CLI test cleanup path' }
    [IO.Directory]::Delete('\\?\' + $resolved, $true)
}

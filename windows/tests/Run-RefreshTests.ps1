<# Detached refresh dispatch/lifecycle tests; Scheduler and setup are mocked. #>
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
function Assert-True([bool]$Condition, [string]$Message) { if (-not $Condition) { throw $Message } }
$source = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
. (Join-Path $source 'windows\AgentWorkstation.Common.ps1')
. (Join-Path $source 'windows\Cli.Common.ps1')
. (Join-Path $source 'windows\Refresh.Common.ps1')
. (Join-Path $source 'windows\Webhook.Common.ps1')
$temporary = Join-Path ([IO.Path]::GetTempPath()) ('basaltwater-refresh-' + [guid]::NewGuid().ToString('N'))
$savedLocal = $env:LOCALAPPDATA
New-Item -ItemType Directory -Path $temporary | Out-Null
try {
    $env:LOCALAPPDATA = $temporary
    $saved = [pscustomobject]@{ Source = $source; OwnerSid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value }
    function Read-NativeCliSetup { return $saved }
    function New-ScheduledTaskAction($Execute, $Argument) { return @{ Execute = $Execute; Arguments = $Argument } }
    function New-ScheduledTaskPrincipal($UserId, $LogonType, $RunLevel) { return @{ UserId = $UserId; LogonType = $LogonType; RunLevel = $RunLevel } }
    function New-ScheduledTaskSettingsSet($ExecutionTimeLimit, [switch]$AllowStartIfOnBatteries, [switch]$DontStopIfGoingOnBatteries) { return @{ Limit = $ExecutionTimeLimit } }
    function Register-ScheduledTask($TaskName, $TaskPath, $Action, $Principal, $Settings, [switch]$Force) { $script:Task = @{ Action = $Action; Principal = $Principal } }
    function Start-ScheduledTask($TaskName, $TaskPath) {
        if ($script:WorkerStartedBeforeFailure) {
            $id = $TaskName.Substring('Basaltwater-Refresh-'.Length)
            $running = Read-NativeRefreshReceipt $id
            $running.Status = 'running'; $running.WorkerPid = $PID
            $self = Get-Process -Id $PID
            try { $running.WorkerStartedUtc = $self.StartTime.ToUniversalTime().ToString('o') }
            finally { $self.Dispose() }
            Write-NativeRefreshReceipt $running
            $script:DispatchClaim = [IO.File]::Open((Join-Path (Get-NativeRefreshDirectory $id) 'claim.lock'), 'OpenOrCreate', 'ReadWrite', 'None')
            $script:DispatchId = $id
            throw 'fixture ambiguous dispatch failure'
        }
        if ($script:DispatchFailure) { throw 'fixture dispatch failure' }
    }
    function Unregister-ScheduledTask($TaskName, $TaskPath, [switch]$Confirm) { }
    function Show-NativeDesktopNotification { }
    function Get-NativeRefreshBoot { return $script:Boot }
    function Invoke-NativePowerShell7Installer($Shell, $Installer, $Options) {
        $script:Received = $Options
        if ($script:Flood) {
            # Leave one byte for a multibyte character at the retention boundary.
            $line = 'x' * (1MB - [Environment]::NewLine.Length)
            for ($i = 0; $i -lt 15; $i++) { Write-Host $line }
            Write-Host (('x' * (1MB - 1)) + [char]0x03bb)
            Write-Host 'discard after truncation'
            throw 'private oversized fixture failure'
        }
        Write-Host 'fixture setup output'
        Write-Host 'fixture second line'
        if ($script:Failure) {
            $script:FailureReader = [IO.File]::Open((Join-Path (Get-NativeRefreshDirectory $Id) 'setup.log'), 'Open', 'Read', 'ReadWrite')
            throw 'private fixture failure'
        }
    }
    $script:DispatchFailure = $false; $script:Failure = $false; $script:Flood = $false; $script:Received = $null
    $script:Boot = '639200000000000000'
    $script:WorkerStartedBeforeFailure = $false; $script:DispatchClaim = $null
    $storageRoot = "F:\cache & quote's " + [char]0x03bb
    $argsForRefresh = @('-Profile','agent_windows','-Resume','-UpdateSource','-NoRestartT3','-NoReboot','-StorageRoot',$storageRoot)
    $argsForRefresh += @('-ImageMagick','-RenderDoc','-ObsStudio','-Jq','-MaterialMaker','-Blender','-SkipWingetUpgrade')
    $argsForRefresh += @('-AgentTool','claude,antigravity')
    $webhook = 'https://panel.example.invalid/api/v1/notifications#fixture_webhook_token_012345678901'
    $otherWebhook = 'https://hooks.example.invalid/setup?groups=one,two'
    $protected = @((Protect-NativeWebhook $webhook), (Protect-NativeWebhook $otherWebhook)) -join ','
    $argsForRefresh += @('-ProtectedWebhook',$protected,'-NotificationLevel','warning')
    $cli = Join-Path $source 'windows\Invoke-Basaltw.ps1'
    $response = & powershell.exe -NoProfile -ExecutionPolicy Bypass -File $cli refresh --status --json | ConvertFrom-Json
    Assert-True ($LASTEXITCODE -eq 1 -and $response.issue -eq 'refresh_job_unavailable' -and
        $response.error -match 'No detached refresh') 'Empty history did not explain the missing refresh'
    # Failure before dispatch must not leave a job without a readable receipt.
    foreach ($stage in 'boot','write') {
        & {
            if ($stage -eq 'boot') {
                function Get-NativeRefreshBoot { throw 'fixture initialization failure' }
            } else {
                function Set-Content { throw 'fixture initialization failure' }
            }
            $failed = $false
            try { Start-NativeRefresh $saved $source $argsForRefresh | Out-Null }
            catch { $failed = $_.Exception.Message -match 'fixture initialization failure' }
            Assert-True $failed "Unexpected result of refresh initialization failure at $stage"
        }
        $jobs = @(Get-ChildItem -LiteralPath (Join-Path $temporary 'Basaltwater\refresh') -Directory)
        Assert-True ($jobs.Count -eq 0) "Failed $stage left an incomplete refresh directory"
    }
    $job = Start-NativeRefresh $saved $source $argsForRefresh
    Assert-True ($job.Status -eq 'queued' -and $script:Task.Principal.RunLevel -eq 'Limited' -and
        $script:Task.Action.Arguments -match '-WindowStyle Hidden') 'Refresh did not detach as a hidden limited-account task'
    $firstId = $job.Id
    $blocked = $false
    try { Start-NativeRefresh $saved $source $argsForRefresh | Out-Null } catch { $blocked = $_.Exception.Message -match 'still pending' }
    Assert-True $blocked 'Concurrent refreshes were dispatched'
    # PowerShell 7 state has no BOM; the PowerShell 5.1 dispatcher must read UTF-8.
    $receiptPath = Join-Path (Get-NativeRefreshDirectory $job.Id) 'receipt.json'
    Assert-True ((Get-Content -LiteralPath $receiptPath -Raw) -notmatch 'panel\.example|hooks\.example|fixture_webhook') 'Detached refresh receipt exposed the webhook'
    [IO.File]::WriteAllText($receiptPath, [IO.File]::ReadAllText($receiptPath), [Text.UTF8Encoding]::new($false))
    # Keep a progress reader open across a real NTFS receipt replacement. It
    # must retain valid old JSON while new readers see the complete new receipt.
    $snapshot = [IO.File]::Open($receiptPath, 'Open', 'Read', ([IO.FileShare]::ReadWrite -bor [IO.FileShare]::Delete))
    $snapshotReader = New-Object IO.StreamReader($snapshot, [Text.Encoding]::UTF8)
    try {
        $receipt = Read-NativeRefreshReceipt $job.Id
        $receipt | Add-Member NoteProperty ProgressFixture 'updated'
        Write-NativeRefreshReceipt $receipt
        Assert-True (-not ($snapshotReader.ReadToEnd() | ConvertFrom-Json).PSObject.Properties['ProgressFixture'] -and
            (Read-NativeRefreshReceipt $job.Id).ProgressFixture -eq 'updated') 'Concurrent reader/writer saw partial JSON or blocked receipt replacement'
    } finally { $snapshotReader.Dispose() }
    & {
        # Model an older reader denying delete sharing; release it at the first
        # retry, without sleeps or timing-dependent overlap.
        $held = [IO.File]::OpenRead($receiptPath)
        $script:ReceiptRetry = $false
        function Start-Sleep($Milliseconds) {
            Assert-True ($Milliseconds -eq 50) 'Receipt retry was unbounded'
            $script:ReceiptRetry = $true
            $held.Dispose()
        }
        try { Write-NativeRefreshReceipt (Read-NativeRefreshReceipt $job.Id) }
        finally { $held.Dispose() }
        Assert-True $script:ReceiptRetry 'Receipt replacement did not tolerate an overlapping legacy reader'
    }
    Invoke-NativeRefreshWorker $job.Id
    $receipt = Read-NativeRefreshReceipt $job.Id
    Assert-True ($receipt.Status -eq 'complete' -and $script:Received.NoRestartT3 -and $script:Received.NoReboot -and $script:Received.StorageRoot -ceq $storageRoot) 'Refresh worker lost typed options, Unicode storage paths or completion'
    Assert-True ($script:Received.ImageMagick -and $script:Received.RenderDoc -and $script:Received.ObsStudio -and $script:Received.Jq) 'Detached refresh dropped utility switches'
    Assert-True $script:Received.MaterialMaker 'Detached refresh dropped the Material Maker selection'
    Assert-True $script:Received.Blender 'Detached refresh dropped the Blender selection'
    Assert-True $script:Received.SkipWingetUpgrade 'Detached refresh dropped the WinGet upgrade opt-out'
    Assert-True ($script:Received.AgentTool -ceq 'claude,antigravity') 'Detached refresh dropped the provider selection'
    $targets = @(Read-NativeWebhookTargets $script:Received.ProtectedWebhook)
    Assert-True ($script:Received.NotificationLevel -eq 'warning' -and $targets.Count -eq 2 -and
        ($targets[0].Url + '#' + $targets[0].Token) -ceq $webhook -and $targets[1].Url -ceq $otherWebhook) 'Detached refresh changed the encrypted webhook settings'
    Assert-True ((Get-Content -LiteralPath $receipt.Log -Raw) -match 'fixture setup output') 'Detached refresh omitted output logs'
    Assert-True ((Get-NativeRefreshElapsed ([pscustomobject]@{ StartedUtc = '2026-10-30T11:00:00Z'; CompletedUtc = '2026-10-30T11:01:07Z' })) -eq 67) 'Reconnected progress showed follow uptime instead of job duration'
    $follow = Watch-NativeRefresh $job.Id 6>&1
    Assert-True (@($follow | Where-Object { $_ -is [int] -and $_ -eq 0 }).Count -eq 1 -and
        ($follow | Out-String) -match 'fixture second line') 'Following a completed job lost output or exit status'
    Assert-True ((Get-NativeRefreshSummary ([pscustomobject]@{ Status = 'queued' })) -match 'Waiting') 'Queued progress did not explain the wait'
    Assert-True ((Get-NativeRefreshSummary ([pscustomobject]@{ Status = 'cleanup-uncertain' })) -match 'installer may still be running') 'Uncertain progress encouraged a blind retry'
    & {
        $receipt.Status = 'running'; $receipt.CompletedUtc = $null
        Write-NativeRefreshReceipt $receipt
        function Start-Sleep($Milliseconds) {
            Assert-True ($Milliseconds -eq 500) 'Live follow did not use the expected status interval'
            $append = [IO.File]::Open($receipt.Log, 'Append', 'Write', 'Read')
            try {
                $bytes = [Text.Encoding]::UTF8.GetBytes('fixture live third line' + [Environment]::NewLine)
                $append.Write($bytes, 0, $bytes.Length)
            } finally { $append.Dispose() }
            $receipt.Status = 'complete'; $receipt.CompletedUtc = [datetime]::UtcNow.ToString('o')
            Write-NativeRefreshReceipt $receipt
        }
        $follow = Watch-NativeRefresh $job.Id 6>&1
        $text = $follow | Out-String
        Assert-True (@($follow | Where-Object { $_ -is [int] -and $_ -eq 0 }).Count -eq 1 -and
            $text -match 'fixture live third line' -and [regex]::Matches($text, 'fixture second line').Count -eq 1 -and
            $text -match 'elapsed' -and $text -match '\[complete\]') 'Live follow repeated output or lost updates, elapsed time, completion or result'
    }
    $script:Failure = $true
    $job = Start-NativeRefresh $saved $source $argsForRefresh
    $script:FailureReader = $null
    try { Invoke-NativeRefreshWorker $job.Id }
    finally { if ($script:FailureReader) { $script:FailureReader.Dispose() } }
    $receipt = Read-NativeRefreshReceipt $job.Id
    Assert-True ($receipt.Status -eq 'failed' -and ($receipt | ConvertTo-Json) -notmatch 'private fixture failure') 'Worker failure was hidden or leaked vendor detail into receipt'
    Assert-True ((Get-Content -LiteralPath $receipt.Log -Raw) -match 'Refresh failed. Inspect setup output') 'Live log reader prevented the worker failure summary'
    $follow = Watch-NativeRefresh $job.Id 6>&1
    Assert-True (@($follow | Where-Object { $_ -is [int] -and $_ -eq 1 }).Count -eq 1) 'Following failed refresh returned success'
    $script:Failure = $false
    $job = Start-NativeRefresh $saved $source $argsForRefresh
    $queued = Read-NativeRefreshReceipt $job.Id
    $queued.Options.AgentTool = 'claude,unknown'
    Write-NativeRefreshReceipt $queued
    $script:Received = $null
    Invoke-NativeRefreshWorker $job.Id
    Assert-True ((Read-NativeRefreshReceipt $job.Id).Status -eq 'failed' -and $null -eq $script:Received) 'Worker accepted invalid saved providers'
    foreach ($logCase in @('existing', 'mismatched', 'missing')) {
        $job = Start-NativeRefresh $saved $source $argsForRefresh
        $queued = Read-NativeRefreshReceipt $job.Id
        if ($logCase -eq 'mismatched') { $queued.Log = Join-Path $temporary 'unrelated.txt' }
        $original = $queued.Log
        if ($logCase -eq 'missing') { $queued.PSObject.Properties.Remove('Log') }
        else { [IO.File]::WriteAllText($original, 'unchanged') }
        Write-NativeRefreshReceipt $queued
        $script:Received = $null
        Invoke-NativeRefreshWorker $job.Id
        $receipt = Read-NativeRefreshReceipt $job.Id
        Assert-True ($receipt.Status -eq 'failed' -and $receipt.CompletedUtc -and $null -eq $script:Received -and
            $receipt.Log -eq $job.Log) "Refresh did not settle before setup for $logCase log"
        if ($logCase -ne 'missing') {
            Assert-True ([IO.File]::ReadAllText($original) -ceq 'unchanged') "Refresh modified the $logCase log"
        }
    }
    $script:Flood = $true
    $job = Start-NativeRefresh $saved $source $argsForRefresh
    Invoke-NativeRefreshWorker $job.Id
    $receipt = Read-NativeRefreshReceipt $job.Id
    Assert-True ($receipt.Status -eq 'failed' -and $receipt.LogTruncated -and
        (Get-Item -LiteralPath $job.Log).Length -eq (16MB - 1)) 'Failure output exceeded the log cap or split a UTF-8 character'
    $script:Flood = $false
    $script:DispatchFailure = $true
    $failed = $false
    try { Start-NativeRefresh $saved $source $argsForRefresh | Out-Null } catch { $failed = $true }
    Assert-True $failed 'Scheduler dispatch failure was hidden'
    $all = @(Get-ChildItem -LiteralPath (Join-Path $temporary 'Basaltwater\refresh') -Filter receipt.json -Recurse | ForEach-Object { Get-Content $_.FullName -Raw | ConvertFrom-Json })
    Assert-True (@($all | Where-Object Status -eq 'dispatch-failed').Count -eq 1) 'Dispatch failure left a queued receipt'
    $script:DispatchFailure = $false
    $script:WorkerStartedBeforeFailure = $true
    try {
        $failed = $false
        try { Start-NativeRefresh $saved $source $argsForRefresh | Out-Null } catch { $failed = $_.Exception.Message -match 'ambiguous dispatch failure' }
        $running = Get-NativeRefreshStatus $script:DispatchId
        Assert-True ($failed -and $running.Status -eq 'running' -and -not $running.CompletedUtc) 'Dispatch error replaced an active worker receipt with terminal failure'
    } finally { $script:DispatchClaim.Dispose(); $script:WorkerStartedBeforeFailure = $false }
    $running.Status = 'complete'; $running.CompletedUtc = [datetime]::UtcNow.ToString('o')
    Write-NativeRefreshReceipt $running
    $job = Start-NativeRefresh $saved $source $argsForRefresh
    Stop-NativeQueuedRefresh $job.Id | Out-Null
    Assert-True ((Read-NativeRefreshReceipt $job.Id).Status -eq 'cancelled') 'Queued refresh cancellation was not durable'
    # A dead guardian cannot establish whether its installer is still running.
    $job = Start-NativeRefresh $saved $source $argsForRefresh
    $orphan = Read-NativeRefreshReceipt $job.Id
    $orphan.Status = 'running'; $orphan.WorkerPid = 999999; $orphan.WorkerStartedUtc = '2000-01-01T00:00:00Z'
    Write-NativeRefreshReceipt $orphan
    Assert-True ((Get-NativeRefreshStatus $job.Id).Status -eq 'cleanup-uncertain') 'Dead worker falsely reported running'
    $held = [IO.File]::Open((Join-Path $temporary 'Basaltwater\setup.lock'), 'OpenOrCreate', 'ReadWrite', 'None')
    try {
        $blocked = $false
        try { Start-NativeRefresh $saved $source $argsForRefresh | Out-Null } catch { $blocked = $_.Exception.Message -match 'installer may still be running' }
        Assert-True $blocked 'Worker death permitted overlapping setup'
        $script:Boot = '639210000000000000'
        $blocked = $false
        try { Start-NativeRefresh $saved $source $argsForRefresh | Out-Null } catch { $blocked = $true }
        Assert-True ($blocked -and (Read-NativeRefreshReceipt $job.Id).Status -eq 'running') 'Reboot reconciliation raced active setup recovery'
    } finally { $held.Dispose() }
    $claim = [IO.File]::Open((Join-Path (Get-NativeRefreshDirectory $job.Id) 'claim.lock'), 'OpenOrCreate', 'ReadWrite', 'None')
    try {
        $blocked = $false
        try { Start-NativeRefresh $saved $source $argsForRefresh | Out-Null } catch { $blocked = $true }
        Assert-True $blocked 'Reconciliation raced a claimed worker'
    } finally { $claim.Dispose() }
    $script:Received = $null
    $replacement = Start-NativeRefresh $saved $source $argsForRefresh
    $settled = Read-NativeRefreshReceipt $job.Id
    Assert-True ($settled.Status -eq 'interrupted' -and $settled.CompletedUtc -and $null -eq $script:Received) 'Reboot recovery replayed setup or left an orphan blocking refresh'
    Stop-NativeQueuedRefresh $replacement.Id | Out-Null
    # Legacy receipts also recover after a boot; queued requests must never replay.
    $old = Start-NativeRefresh $saved $source $argsForRefresh
    $legacy = Read-NativeRefreshReceipt $old.Id
    $legacy.PSObject.Properties.Remove('Boot')
    Write-NativeRefreshReceipt $legacy
    $legacyPath = Join-Path (Get-NativeRefreshDirectory $old.Id) 'receipt.json'
    [IO.File]::SetLastWriteTimeUtc($legacyPath, [datetime]::new(([long]$script:Boot - 10000), [DateTimeKind]::Utc))
    $blocked = $false
    try { Invoke-NativeRefreshWorker $old.Id } catch { $blocked = $_.Exception.Message -match 'queued before reboot' }
    Assert-True $blocked 'Old queued refresh was replayed after login'
    $replacement = Start-NativeRefresh $saved $source $argsForRefresh
    Assert-True ((Read-NativeRefreshReceipt $old.Id).Status -eq 'interrupted') 'Legacy orphan still blocks detached refresh'
    Stop-NativeQueuedRefresh $replacement.Id | Out-Null
    # A recent write to an old receipt and a partial submission must not hide
    # the newest job. Use explicit times to avoid filesystem timestamp races.
    [IO.Directory]::SetCreationTimeUtc((Get-NativeRefreshDirectory $replacement.Id), [DateTime]::UtcNow.AddMinutes(1))
    Write-NativeRefreshReceipt (Read-NativeRefreshReceipt $firstId)
    New-Item -ItemType Directory -Path ((Get-NativeRefreshDirectory ('a' * 32)) + '.pending') | Out-Null
    foreach ($flag in @('', '--json', $firstId)) {
        $cliArgs = @('refresh','--status')
        if ($flag) { $cliArgs += $flag }
        $response = & powershell.exe -NoProfile -ExecutionPolicy Bypass -File $cli @cliArgs | ConvertFrom-Json
        $expected = if ($flag -eq $firstId) { $firstId } else { $replacement.Id }
        Assert-True ($LASTEXITCODE -eq 0 -and $response.ok -and $response.job.id -eq $expected -and
            $response.summary -and $response.elapsed_seconds -ge 0) 'Status lost the requested job or progress'
    }
    Write-Host 'Native detached refresh tests passed.'
} finally {
    $env:LOCALAPPDATA = $savedLocal
    $resolved = [IO.Path]::GetFullPath($temporary)
    if (-not $resolved.StartsWith([IO.Path]::GetTempPath(), [StringComparison]::OrdinalIgnoreCase)) { throw 'Unsafe test cleanup' }
    Remove-Item -LiteralPath $resolved -Recurse -Force
}

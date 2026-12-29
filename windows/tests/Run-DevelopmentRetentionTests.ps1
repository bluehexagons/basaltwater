<# Offline task record removal tests. Scheduler reads are mocked; files are temporary. #>
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
. (Join-Path $PSScriptRoot '..\Development.Common.ps1')
. (Join-Path $PSScriptRoot '..\Development.Retention.ps1')
function Assert-True([bool]$Condition, [string]$Message) { if (-not $Condition) { throw $Message } }
function Assert-Throws([scriptblock]$Action, [string]$Pattern) {
    $caught = $null
    try { & $Action | Out-Null } catch { $caught = $_ }
    if (-not $caught -or $caught.Exception.Message -notmatch $Pattern) { throw "Expected $Pattern; received $caught" }
    return $caught.Exception
}
$temporary = Join-Path ([IO.Path]::GetTempPath()) ('basaltwater-task-retention-' + [guid]::NewGuid().ToString('N'))
$savedLocal = $env:LOCALAPPDATA
$script:Registered = @()
function Get-ScheduledTask { return $script:Registered }
function New-FixtureTask([string]$Digit, $Age, [string]$Project) {
    $id = $Digit * 32
    $directory = Join-Path $root $id
    New-Item -ItemType Directory -Path $directory | Out-Null
    $completed = if ($null -ne $Age) { [DateTime]::UtcNow.AddDays(-$Age).ToString('o') } else { $null }
    @{ Id = $id; OwnerSid = (Get-DevelopmentSid); TaskName = "Basaltwater Development $id"; Project = $Project; CompletedUtc = $completed
        State = $(if ($completed) { 'failed' } else { 'running' }); CreatedUtc = [DateTime]::UtcNow.AddDays(-90).ToString('o') } |
        ConvertTo-Json | Set-Content -LiteralPath (Join-Path $directory 'receipt.json') -Encoding UTF8
    foreach ($name in @('guardian.lock', 'stdout.log')) { [IO.File]::WriteAllText((Join-Path $directory $name), 'fixture') }
    return $directory
}
function Get-FixtureContent {
    # Directory timestamps settle late on NTFS, so compare names and contents.
    return @(Get-ChildItem -LiteralPath $state -Recurse | Sort-Object FullName | ForEach-Object {
        if ($_.PSIsContainer) { $_.FullName } else { $_.FullName + ' ' + (Get-FileHash -LiteralPath $_.FullName).Hash }
    }) -join "`n"
}
function Get-FixtureTasks { return (@(Get-ChildItem -LiteralPath $root | ForEach-Object { $_.Name.Substring(0, 1) }) | Sort-Object) -join '' }
try {
    $env:LOCALAPPDATA = $temporary
    $state = Join-Path $temporary 'Basaltwater'; $root = Get-DevelopmentRoot
    $result = Invoke-DevelopmentPrune @('prune', '--apply')
    Assert-True ($result.matched -eq 0 -and -not (Test-Path -LiteralPath $state)) 'Pruning an absent store created state'
    foreach ($arguments in @(@('--older-than', '0'), @('--older-than', '3651'), @('--older-than', '1.5'), @('--older-than'), @('--apply', '--apply'), @('--force'), @('TASK'))) {
        $failure = Assert-Throws { Invoke-DevelopmentPrune (@('prune') + $arguments) } 'Usage|Missing value'
        Assert-True ($failure -is [ArgumentException]) "Invalid prune arguments were not a usage error: $arguments"
    }

    New-Item -ItemType Directory -Path $root | Out-Null
    $old = New-FixtureTask '1' 40 'C:\fixture\one'
    foreach ($fixture in @(@('2', 40, 'C:\fixture\two'), @('3', 10, 'C:\fixture\one'), @('4', $null, 'C:\fixture\one'))) { [void](New-FixtureTask @fixture) }
    New-Item -ItemType Directory -Path (Join-Path $root ('5' * 32)) | Out-Null
    $before = Get-FixtureContent
    $result = Invoke-DevelopmentPrune @('prune')
    Assert-True (-not $result.applied -and $result.matched -eq 2 -and $result.removed -eq 0 -and $result.kept_recent -eq 1 -and
        $result.kept_unfinished -eq 1 -and $result.records_skipped -eq 1 -and $result.matched_bytes -gt 28) 'Preview reported the wrong records'
    Assert-True ($before -ceq (Get-FixtureContent)) 'Preview wrote to the task store'
    $result = Invoke-DevelopmentPrune @('prune', '--project', 'C:\fixture\ONE\', '--older-than', '5')
    Assert-True ((@($result.tasks.task | ForEach-Object { $_.Substring(0, 1) }) -join '') -eq '13') 'Project or age filter selected the wrong records'

    # Setup or a submission holds the admission lock while it reads every record.
    $held = [IO.File]::Open((Join-Path $state 'setup.lock'), 'OpenOrCreate', 'ReadWrite', 'None')
    try {
        $failure = Assert-Throws { Invoke-DevelopmentPrune @('prune', '--apply') } 'No record was removed'
        Assert-True ($failure.Data['effect'] -eq 'none' -and (Get-FixtureTasks) -eq '12345') 'Prune ignored the admission lock'
    } finally { $held.Dispose() }

    # A held guardian lease or a remaining registration keeps the whole record.
    $script:Registered = @([pscustomobject]@{ TaskName = 'Basaltwater Development ' + ('2' * 32) })
    $lease = [IO.File]::Open((Join-Path $old 'guardian.lock'), 'Open', 'ReadWrite', 'None')
    try { $result = Invoke-DevelopmentPrune @('prune', '--apply') } finally { $lease.Dispose() }
    Assert-True ($result.in_use -eq 2 -and $result.removed -eq 0 -and (Get-FixtureTasks) -eq '12345' -and
        (Get-Content -LiteralPath (Join-Path $old 'stdout.log') -Raw) -eq 'fixture') 'Prune took a record that was still in use'
    $script:Registered = @()

    # Artifacts can be read-only, deep or linked. Never delete through a link.
    $outside = Join-Path $temporary 'outside'; New-Item -ItemType Directory -Path $outside, (Join-Path $old 'artifacts') | Out-Null
    Set-Content -LiteralPath (Join-Path $outside 'personal.txt') -Value 'keep'
    New-Item -ItemType Junction -Path (Join-Path $old 'artifacts\linked') -Target $outside | Out-Null
    $readOnly = Join-Path $old 'artifacts\read-only.bin'
    [IO.File]::WriteAllBytes($readOnly, (New-Object byte[] 1000)); [IO.File]::SetAttributes($readOnly, 'ReadOnly')
    $deep = '\\?\' + (Join-Path $old 'artifacts') + '\' + ('long-path\' * 30)
    [void][IO.Directory]::CreateDirectory($deep); [IO.File]::WriteAllText($deep + 'proof.txt', 'fixture')
    $interrupted = Join-Path $state ('development-retired-' + ('9' * 32))
    New-Item -ItemType Directory -Path $interrupted | Out-Null
    $result = Invoke-DevelopmentPrune @('prune', '--apply')
    Assert-True ($result.removed -eq 2 -and $result.in_use -eq 0 -and $result.removal_pending -eq 0 -and
        $result.matched_bytes -gt 1000 -and (Get-FixtureTasks) -eq '345') "Prune did not remove the finished records: $($result | ConvertTo-Json -Depth 4)"
    Assert-True (@(Get-ChildItem -LiteralPath $state -Filter 'development-retired-*').Count -eq 0) 'Prune left retired records on disk'
    Assert-True (Test-Path -LiteralPath (Join-Path $outside 'personal.txt')) 'Prune deleted files through a link'
} finally {
    $env:LOCALAPPDATA = $savedLocal
    if (Test-Path -LiteralPath $temporary) { Remove-NativeTree $temporary }
}
Write-Host 'Development record removal tests passed.'

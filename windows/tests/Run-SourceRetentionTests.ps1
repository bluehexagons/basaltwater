<# Offline source retention tests. Tasks and processes are mocked; files are temporary. #>
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
function Assert-True([bool]$Condition, [string]$Message) { if (-not $Condition) { throw $Message } }
. (Join-Path $PSScriptRoot '..\SourceRetention.Common.ps1')
$temporary = Join-Path ([IO.Path]::GetTempPath()) ('basaltwater-retention-' + [guid]::NewGuid().ToString('N'))
$savedLocal = $env:LOCALAPPDATA; $savedRoaming = $env:APPDATA
$state = Join-Path $temporary 'Local\Basaltwater'
$root = Join-Path $state 'source'

function Get-ScheduledTask {
    if ($script:TaskFailure) { throw 'fixture Task Scheduler failure' }
    return $script:Tasks
}
function Get-CimInstance { return $script:Processes }
function New-FixtureSource([string]$Digit, [int]$Age) {
    $path = Join-Path $root ($Digit * 40)
    # Real archives contain paths beyond MAX_PATH.
    $deep = '\\?\' + $path + '\' + ('long-path\' * 30)
    [void][IO.Directory]::CreateDirectory($deep)
    [IO.File]::WriteAllText($deep + 'proof.txt', 'fixture')
    [IO.Directory]::SetCreationTimeUtc($path, [datetime]::UtcNow.AddDays(-$Age))
    return $path
}
function Get-FixtureSources { return (@(Get-ChildItem -LiteralPath $root -Directory | ForEach-Object { $_.Name.Substring(0, 1) }) | Sort-Object) -join '' }
function ConvertTo-FixtureCommand([string]$Text) { return [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($Text)) }

try {
    $env:LOCALAPPDATA = Join-Path $temporary 'Local'; $env:APPDATA = Join-Path $temporary 'Roaming'
    $script:Tasks = @(); $script:Processes = @(); $script:TaskFailure = $false
    New-Item -ItemType Directory -Path $state | Out-Null
    $result = Remove-NativeStaleSource $state
    Assert-True ($result.Removed -eq 0 -and $result.InUse -eq 0) 'A first setup without staged source was not a no-op'

    # Newest three stay whatever their age, and recent revisions stay beyond that.
    New-Item -ItemType Directory -Path $root | Out-Null
    foreach ($entry in @(@('1', 40), @('2', 39), @('3', 38), @('4', 37), @('5', 36))) { [void](New-FixtureSource $entry[0] $entry[1]) }
    $result = Remove-NativeStaleSource $state
    Assert-True ($result.Removed -eq 2 -and (Get-FixtureSources) -eq '345') 'Retention did not keep the newest three old revisions'
    foreach ($digit in @('6', '7', '8', '9')) { [void](New-FixtureSource $digit 1) }
    $result = Remove-NativeStaleSource $state
    Assert-True ($result.Removed -eq 3 -and (Get-FixtureSources) -eq '6789') 'Retention removed a revision from the last week'

    # Each kind of reference protects its revision, including encoded and UTF-16 text.
    foreach ($digit in @('0', '1', '2', '3', '4', '5', 'a', 'b', 'c')) { [void](New-FixtureSource $digit 30) }
    $path = { param($Digit) Join-Path $root (($Digit * 40) + '\windows\Fixture.ps1') }
    New-Item -ItemType Directory -Path (Join-Path $state 'bin'),
        (Join-Path $env:LOCALAPPDATA 'Microsoft\Windows Terminal\Fragments\Basaltwater'),
        (Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs') -Force | Out-Null
    @{ Source = (& $path '0') } | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $state 'wsl-setup.json') -Encoding UTF8
    @{ Source = (& $path '1') } | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $state 'bin\cli-source.json') -Encoding UTF8
    @{ commandline = (& $path '2') } | ConvertTo-Json |
        Set-Content -LiteralPath (Join-Path $env:LOCALAPPDATA 'Microsoft\Windows Terminal\Fragments\Basaltwater\profiles.json') -Encoding UTF8
    [IO.File]::WriteAllBytes((Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs\Basaltwater Development.lnk'),
        [byte[]](@(76) + [Text.Encoding]::Unicode.GetBytes((& $path '3'))))
    $script:Tasks = @(
        [pscustomobject]@{ Actions = @([pscustomobject]@{ ClassId = 'fixture COM handler' }) }
        [pscustomobject]@{ Actions = @([pscustomobject]@{ Execute = 'powershell.exe'; WorkingDirectory = $null
            Arguments = '-NoProfile -ExecutionPolicy Bypass -EncodedCommand ' + (ConvertTo-FixtureCommand "& '$(& $path '4')'") }) }
        [pscustomobject]@{ Actions = @([pscustomobject]@{ Execute = 'powershell.exe'; WorkingDirectory = $null
            Arguments = '-File "' + (& $path '5').ToUpperInvariant() + '"' }) })
    $script:Processes = @([pscustomobject]@{ CommandLine = $null }, [pscustomobject]@{ CommandLine = 'tool.exe -e not/really+base64text' },
        [pscustomobject]@{ CommandLine = '"pwsh.exe" -NoExit -enc "' + (ConvertTo-FixtureCommand "& '$(& $path 'a')'") + '"' },
        [pscustomobject]@{ CommandLine = 'pwsh.exe -File ' + (& $path 'b') })
    $result = Remove-NativeStaleSource $state
    Assert-True ($result.Removed -eq 1 -and (Get-FixtureSources) -eq '0123456789ab') "Retention lost a referenced revision: $(Get-FixtureSources)"

    # Unreadable references stop the removal without failing setup.
    $script:Tasks = @(); $script:Processes = @(); $script:TaskFailure = $true
    $output = Invoke-NativeSourceRetention $state 6>&1 | Out-String
    Assert-True ($output -match 'WARNING.*fixture Task Scheduler failure' -and (Get-FixtureSources) -eq '0123456789ab') 'Retention removed source without knowing its references'
    $script:TaskFailure = $false

    # An open file keeps its whole revision usable. Unexpected names and links are never touched.
    foreach ($file in @('wsl-setup.json', 'bin\cli-source.json')) { Remove-Item -LiteralPath (Join-Path $state $file) }
    Remove-Item -LiteralPath $env:APPDATA, (Join-Path $env:LOCALAPPDATA 'Microsoft') -Recurse
    $link = Join-Path $root ('d' * 40)
    $open = [IO.File]::Open(('\\?\' + (Join-Path $root ('a' * 40)) + '\' + ('long-path\' * 30) + 'proof.txt'), 'Open', 'Read', 'ReadWrite')
    try {
        $outside = Join-Path $temporary 'outside'; New-Item -ItemType Directory -Path $outside, (Join-Path $root 'notes') | Out-Null
        Set-Content -LiteralPath (Join-Path $outside 'personal.txt') -Value 'keep'
        New-Item -ItemType Junction -Path $link -Target $outside | Out-Null
        [IO.Directory]::SetCreationTimeUtc((Join-Path $root 'notes'), [datetime]::UtcNow.AddDays(-60))
        $interrupted = Join-Path $state ('source-retired-' + ('e' * 40))
        New-Item -ItemType Directory -Path (Join-Path $interrupted 'windows') | Out-Null
        $output = Invoke-NativeSourceRetention $state 6>&1 | Out-String
        # 1-5, 0 and b are pruned here, plus the interrupted removal.
        Assert-True ($output -match 'Removed 8 old' -and $output -match 'Kept 1 old' -and (Get-FixtureSources) -eq '6789adn') "Unexpected retention result: $output $(Get-FixtureSources)"
        Assert-True (-not (Test-Path -LiteralPath $interrupted)) 'An interrupted removal was not finished'
    } finally {
        $open.Dispose()
        if (Test-Path -LiteralPath $link) { [IO.Directory]::Delete($link) }
    }
    # A link inside a pruned revision is removed, not followed, and read-only files go too.
    New-Item -ItemType Junction -Path (Join-Path $root (('a' * 40) + '\linked')) -Target $outside | Out-Null
    $locked = Join-Path $root (('a' * 40) + '\nested\read-only.txt')
    New-Item -ItemType Directory -Path (Split-Path -Parent $locked) | Out-Null
    Set-Content -LiteralPath $locked -Value 'fixture'; [IO.File]::SetAttributes($locked, 'ReadOnly')
    [IO.Directory]::SetCreationTimeUtc((Join-Path $root ('a' * 40)), [datetime]::UtcNow.AddDays(-30))
    $result = Remove-NativeStaleSource $state
    Assert-True (Test-Path -LiteralPath (Join-Path $outside 'personal.txt')) 'Retention followed a link out of staged source'
    Assert-True ($result.Removed -eq 1 -and $result.InUse -eq 0 -and (Get-FixtureSources) -eq '6789n') 'Retention did not retry a released revision'
    Assert-True (@(Get-ChildItem -LiteralPath $state -Directory -Filter 'source-retired-*').Count -eq 0) 'Retention left a retired revision behind'
} finally {
    $env:LOCALAPPDATA = $savedLocal; $env:APPDATA = $savedRoaming
    if ([IO.Directory]::Exists($temporary)) { [IO.Directory]::Delete('\\?\' + $temporary, $true) }
}
Write-Host 'Native source retention tests passed.'

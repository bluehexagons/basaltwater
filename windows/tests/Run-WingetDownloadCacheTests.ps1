<# Offline WinGet download cleanup fixture. No live package commands run. #>
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
. (Join-Path $PSScriptRoot '../Bootstrap.Common.ps1')

$root = Join-Path ([IO.Path]::GetTempPath()) ('basaltwater-winget-test-' + [guid]::NewGuid().ToString('N'))
$package = Join-Path $root 'WinGet/Example.Tool.1.2.3'
$standalone = Join-Path $root 'WinGet/defaultState/Example.Tool.1.2.3'
$otherState = Join-Path $root 'WinGet/otherState/Example.Tool.1.2.3'
$outside = Join-Path $root 'outside'
$nested = Join-Path $package 'extracted'
$cutoff = [DateTime]::UtcNow.AddDays(1)
New-Item -ItemType Directory -Path $package, $standalone, $otherState, $outside, $nested -Force | Out-Null
$link = Join-Path $root 'WinGet/Example.Linked.1.0'
try {
    $stale = Join-Path $package ('a' * 64)
    $recent = Join-Path $package ('b' * 64)
    $named = Join-Path $package 'setup.exe'
    $nestedHash = Join-Path $nested ('c' * 64)
    $outsideHash = Join-Path $outside ('d' * 64)
    $standaloneHash = Join-Path $standalone ('e' * 64)
    $otherStateHash = Join-Path $otherState ('f' * 64)
    $busy = Join-Path $package ('0' * 64)
    foreach ($file in @($stale, $recent, $named, $nestedHash, $outsideHash, $standaloneHash, $otherStateHash, $busy)) {
        [IO.File]::WriteAllText($file, 'fixture')
    }
    [IO.File]::SetLastWriteTimeUtc($recent, $cutoff.AddDays(1))
    if ([Environment]::OSVersion.Platform -eq [PlatformID]::Win32NT) {
        New-Item -ItemType Junction -Path $link -Target $outside | Out-Null
    } else {
        New-Item -ItemType SymbolicLink -Path $link -Target $outside | Out-Null
    }
    function Test-WingetDownloadInUse { return $script:WingetRunning }
    $script:WingetRunning = $true
    Clear-StaleWingetDownloads -TempRoot $root -Cutoff $cutoff
    if (-not [IO.File]::Exists($stale)) { throw 'Cleanup removed a download during a package operation' }
    $script:WingetRunning = $false
    Clear-StaleWingetDownloads -TempRoot $root
    if (-not [IO.File]::Exists($stale)) { throw 'Cleanup removed a recent download' }

    function Remove-Item($LiteralPath, $ErrorAction) {
        if ($LiteralPath -eq $busy) { throw 'Fixture file in use' }
        Microsoft.PowerShell.Management\Remove-Item -LiteralPath $LiteralPath -ErrorAction $ErrorAction
    }
    $clearDownloads = ${function:Clear-StaleWingetDownloads}
    function Clear-StaleWingetDownloads { & $clearDownloads -TempRoot $root -Cutoff $cutoff }
    function winget.exe {
        if ([IO.File]::Exists($stale)) { throw 'Stale download was still present at upgrade' }
        if ([IO.File]::Exists($standaloneHash)) { throw 'Stale standalone download was still present at upgrade' }
        if ($args[0] -ne 'upgrade') { throw 'Fixture received an unexpected WinGet operation' }
        $script:UpgradeCalled = $true
        $global:LASTEXITCODE = 0
    }
    $script:UpgradeCalled = $false
    Update-WingetPackages
    if (-not $script:UpgradeCalled) { throw 'Setup did not proceed with the WinGet upgrade' }
    foreach ($file in @($recent, $named, $nestedHash, $outsideHash, $otherStateHash, $busy)) {
        if (-not [IO.File]::Exists($file)) { throw "Cleanup touched protected fixture: $file" }
    }
    Write-Host 'WinGet download cleanup tests passed.'
} finally {
    if ([IO.Directory]::Exists($link)) { [IO.Directory]::Delete($link) }
    [IO.Directory]::Delete($root, $true)
}

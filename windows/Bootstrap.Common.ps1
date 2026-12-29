<# Shared Windows and WSL bootstrap helpers; no work is performed when dot-sourced. #>
function Test-Winget([string]$Path) {
    if (-not $Path) {
        $command = Get-Command winget.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
        if (-not $command) { return $false }
        $Path = $command.Source
    }
    $PSNativeCommandUseErrorActionPreference = $false
    try {
        $version = & $Path --version 2>$null
        return ($LASTEXITCODE -eq 0 -and [bool]$version)
    } catch {
        return $false
    }
}

function Use-WingetAppInstallerAlias {
    if (-not $env:LOCALAPPDATA) { return $false }
    if (Get-Command winget.exe -CommandType Application -ErrorAction SilentlyContinue) { return $false }
    $directory = Join-Path $env:LOCALAPPDATA 'Microsoft\WindowsApps'
    $alias = Join-Path $directory 'winget.exe'
    if (-not (Test-Path -LiteralPath $alias -PathType Leaf) -or -not (Test-Winget $alias)) { return $false }
    # The registered account alias can exist before this process sees it on PATH.
    $entries = @($env:PATH -split ';' | Where-Object { $_ -and $_.Trim('"').TrimEnd('\') -ne $directory })
    $env:PATH = ($entries + $directory) -join ';'
    return $true
}

function Ensure-Winget {
    if ((Test-Winget) -or (Use-WingetAppInstallerAlias)) { return }
    try {
        Add-AppxPackage -RegisterByFamilyName -MainPackage Microsoft.DesktopAppInstaller_8wekyb3d8bbwe
    } catch {
        Write-Host 'App Installer registration did not make WinGet available; trying repair.'
    }
    if ((Test-Winget) -or (Use-WingetAppInstallerAlias)) { return }
    Install-PackageProvider -Name NuGet -Scope CurrentUser -Force | Out-Null
    Install-Module -Name Microsoft.WinGet.Client -Scope CurrentUser -Force -Repository PSGallery
    Import-Module Microsoft.WinGet.Client
    Repair-WinGetPackageManager -Force -Latest
    if (-not ((Test-Winget) -or (Use-WingetAppInstallerAlias))) {
        throw 'WinGet is unavailable after App Installer registration and repair. Update App Installer, check winget --version in a fresh PowerShell window, then rerun setup.'
    }
}

function ConvertTo-WingetOverride([string]$value) {
    # Legacy native argument passing removes embedded quotes. Escape them for
    # the Windows argv parser while keeping the vendor override one argument.
    $mode = Get-Variable PSNativeCommandArgumentPassing -ValueOnly -ErrorAction SilentlyContinue
    if ($PSVersionTable.PSVersion -lt [version]'7.3' -or $mode -eq 'Legacy') {
        return $value.Replace('"', '\"')
    }
    return $value
}

function Test-WingetDownloadDirectory([IO.DirectoryInfo]$Directory) {
    for ($current = $Directory; $current; $current = $current.Parent) {
        $current.Refresh()
        if (-not $current.Exists -or ($current.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            return $false
        }
    }
    return $true
}

function Test-WingetDownloadInUse {
    return [bool](Get-Process -Name winget, wingetdev, AppInstaller, WindowsPackageManagerServer -ErrorAction SilentlyContinue)
}

function Clear-StaleWingetDownloads([string]$TempRoot = [IO.Path]::GetTempPath(),
                                   [DateTime]$Cutoff = [DateTime]::UtcNow.AddDays(-14)) {
    # WinGet's pre-verification installer filename is the bare SHA-256.
    # Successful installs manage their own files. Leave named installers,
    # extracted directories and other account/system caches alone.
    $count = 0
    $bytes = [long]0
    $failed = 0
    $firstError = $null
    $deferred = $false
    try {
        $temp = [IO.DirectoryInfo]::new($TempRoot)
        if (-not $temp.Parent -or $temp.FullName.StartsWith('\\')) { return }
        $cache = [IO.DirectoryInfo]::new([IO.Path]::Combine($temp.FullName, 'WinGet'))
        if (-not (Test-WingetDownloadDirectory $cache)) { return }
        if (Test-WingetDownloadInUse) {
            Write-Host '  WinGet download cleanup deferred while Windows Package Manager is running.'
            return
        }
        # Packaged WinGet uses the base directly. Standalone WinGet adds defaultState.
        $standalone = [IO.DirectoryInfo]::new([IO.Path]::Combine($cache.FullName, 'defaultState'))
        :roots foreach ($root in @($cache, $standalone)) {
            if (-not (Test-WingetDownloadDirectory $root)) { continue }
            foreach ($directory in $root.EnumerateDirectories()) {
                if ($directory.Name -eq 'defaultState' -or -not (Test-WingetDownloadDirectory $directory)) { continue }
                foreach ($file in $directory.EnumerateFiles()) {
                    if ($file.Name -notmatch '\A[A-Fa-f0-9]{64}\z') { continue }
                    $file.Refresh()
                    if (-not $file.Exists -or ($file.Attributes -band [IO.FileAttributes]::ReparsePoint) -or
                        $file.CreationTimeUtc -ge $cutoff -or $file.LastWriteTimeUtc -ge $cutoff) { continue }
                    if (Test-WingetDownloadInUse) {
                        $deferred = $true
                        break roots
                    }
                    if (-not (Test-WingetDownloadDirectory $directory)) { break }
                    try {
                        $size = $file.Length
                        Remove-Item -LiteralPath $file.FullName -ErrorAction Stop
                        $count++
                        $bytes += $size
                    } catch {
                        $failed++
                        if (-not $firstError) { $firstError = $_.Exception.Message }
                    }
                }
            }
        }
    } catch {
        Write-Host "  WinGet download cleanup removed $count stale files ($bytes bytes)."
        Write-Host "  [WARNING] WinGet download cleanup was incomplete: $($_.Exception.Message)"
        return
    }
    Write-Host "  WinGet download cleanup removed $count stale files ($bytes bytes)."
    if ($deferred) { Write-Host '  Remaining WinGet download cleanup deferred while Windows Package Manager is running.' }
    if ($failed) {
        Write-Host "  [WARNING] WinGet download cleanup could not remove $failed stale files. First error: $firstError"
    }
}

function Test-WingetInstallerCancellation([int]$ExitCode) {
    # Raw Win32 codes, HRESULT_FROM_WIN32, and WinGet's mapped cancellation.
    return $ExitCode -in @(1223, 1602, 0x800704C7, 0x80070642, 0x8A15010C)
}

$script:WingetUpgradeRan = $false
$script:WingetRemaining = $null
function Update-WingetPackages {
    Clear-StaleWingetDownloads
    Write-Host 'Upgrading installed packages from configured WinGet sources. Some updates may show a Windows UAC prompt.'
    # Let the explicit exit-code handling below work under PowerShell 7 too.
    $PSNativeCommandUseErrorActionPreference = $false
    & winget.exe upgrade --all --disable-interactivity --silent `
        --accept-source-agreements --accept-package-agreements
    $exitCode = $LASTEXITCODE
    $script:WingetUpgradeRan = $true; $script:WingetRemaining = $null
    # An empty inventory or no applicable update is valid on fresh or current hosts.
    if ($exitCode -in @(-1978335212, -1978335189)) { return }
    # UPDATE_ALL_HAS_FAILURE can come from any installed app. WinGet reports
    # individual installer codes above the aggregate failure.
    if ($exitCode -eq -1978335188) {
        Write-Warning ("WinGet package upgrade completed with failures (exit code $exitCode). " +
            'Basaltwater will continue checking required tools. Review the per-package output above. ' +
            'Installer exit code 1602 indicates cancellation, which can happen if a UAC prompt is missed or declined. ' +
            'Retry affected updates separately when you can respond to any prompts.')
        return
    }
    if (Test-WingetInstallerCancellation $exitCode) {
        Write-Warning "WinGet package upgrade was cancelled (exit code $exitCode). Basaltwater will continue checking required tools. Check for a missed or declined UAC prompt before retrying the updates."
        return
    }
    Assert-WingetOperationSucceeded $exitCode 'WinGet package upgrade' 'WinGet bulk upgrade'
}

function Test-WingetPackageInstalled([string]$PackageId) {
    & winget.exe list --id $PackageId --exact --source winget --accept-source-agreements | Out-Null
    return $LASTEXITCODE -eq 0
}

function Test-WingetUpdateSkipped([string]$PackageId) {
    # The bulk upgrade leaves out updates it cannot apply without naming them,
    # for example when a per-user copy has a machine-wide replacement. Anything
    # WinGet still lists afterwards was not updated. Read that list once.
    if (-not $script:WingetUpgradeRan) { return $false }
    if ($null -eq $script:WingetRemaining) {
        $script:WingetRemaining = (& winget.exe upgrade --source winget --disable-interactivity --accept-source-agreements | Out-String -Width 4096)
    }
    return $script:WingetRemaining -match ('(?<!\S)' + [regex]::Escape($PackageId) + '(?!\S)')
}

function Install-WingetSkippedRelease([string]$PackageId, [string]$Label) {
    # --force runs the installer directly, past WinGet's check of the old copy.
    Write-Host "Installing the $PackageId release that the bulk upgrade skipped. This may show a Windows UAC prompt."
    & winget.exe install --id $PackageId --exact --source winget --silent --disable-interactivity `
        --accept-source-agreements --accept-package-agreements --force
    $exitCode = $LASTEXITCODE
    $script:WingetRemaining = $null
    if ($exitCode -eq 0) {
        Write-Host '  The previous release stays installed. Remove it in Windows Settings when no project needs it.'
        return
    }
    try { Assert-WingetOperationSucceeded $exitCode $Label $PackageId }
    catch {
        if ($_.Exception.Data['Basaltwater.WindowsRestartRequired']) { throw }
        # The installed release still works, so a failed update does not stop setup.
        Write-Host "  [WARNING] $($_.Exception.Message) Setup continues with the installed release."
    }
}

function Ensure-WingetPackage([string]$packageId, [string]$label, [string]$Override = '', [switch]$AllowUpgrade, [switch]$SideBySide) {
    $PSNativeCommandUseErrorActionPreference = $false
    if (-not $AllowUpgrade -and (Test-WingetPackageInstalled $packageId)) {
        Write-Host "Using installed WinGet package: $packageId"
        if (-not (Test-WingetUpdateSkipped $packageId)) { return }
        # Only for packages whose releases coexist. Others could end up installed twice.
        if ($SideBySide) { Install-WingetSkippedRelease $packageId $label }
        else {
            Write-Host "  [WARNING] WinGet lists a newer $packageId but did not install it. To retry or see why, run: winget upgrade --id $packageId --exact"
        }
        return
    }
    $arguments = @('install', '--id', $packageId, '--exact', '--source', 'winget',
                   '--accept-source-agreements', '--accept-package-agreements')
    # Guard against a match appearing between the list and install calls.
    if (-not $AllowUpgrade) { $arguments += '--no-upgrade' }
    if ($Override) { $arguments += @('--override', (ConvertTo-WingetOverride $Override)) }
    & winget.exe @arguments
    $exitCode = $LASTEXITCODE
    if ($exitCode -eq 0) { return }
    # WinGet can report no applicable upgrade or package already installed.
    # Confirm the package is registered before the caller checks its tools.
    if ($exitCode -in @(0x8A15002B, 0x8A150061) -and (Test-WingetPackageInstalled $packageId)) { return }
    Assert-WingetOperationSucceeded $exitCode $label $packageId
}

function Assert-WingetOperationSucceeded([int]$exitCode, [string]$label, [string]$target) {
    if ($exitCode -eq 0) { return }
    # Raw installer exits and WinGet's mapped reboot HRESULTs.
    if ($exitCode -in @(1641, 3010, -1978334967, -1978334966, -1978334965)) {
        $failure = New-Object InvalidOperationException("$label requires a Windows restart. Restart, then rerun the same setup command.")
        $failure.Data['Basaltwater.WindowsRestartRequired'] = $true
        $failure.Data['Basaltwater.WindowsRestartReason'] = "$target (installer exit code $exitCode)"
        throw $failure
    }
    if (Test-WingetInstallerCancellation $exitCode) {
        throw "$label was cancelled (exit code $exitCode). Check for a missed or declined UAC prompt and retry from the Windows desktop."
    }
    if ($exitCode -eq 0x8A150006) {
        throw "$label failed (exit code $exitCode, 0x8A150006). Check the installer exit code in the WinGet output above. If it reports 1602, check for a missed or declined UAC prompt."
    }
    throw "$label failed (exit code $exitCode)"
}

function Get-UbuntuInitProcess([string]$Distribution) {
    $init = & wsl.exe --distribution $Distribution --user root --exec /usr/bin/cat /proc/1/comm
    if ($LASTEXITCODE -ne 0) { throw 'Could not check Ubuntu systemd readiness' }
    return ($init | Select-Object -Last 1)
}

function Get-UbuntuSetupArguments($Selection) {
    $arguments = @('--system-type', 'server_wsl', '--username', $Selection.LinuxUser, '--machine', 'wsl', '--refresh-packages')
    if ($Selection.Node) { $arguments += '--node' }
    if ($Selection.Python) { $arguments += '--python' }
    if ($Selection.Go) { $arguments += '--go' }
    foreach ($tool in $Selection.AgentTool) { $arguments += @('--agent-tool', $tool) }
    return $arguments
}

<# Retention for pinned setup source. Callers hold setup.lock, so no other setup
   is staging, selecting or running a revision while these functions decide. #>
. (Join-Path $PSScriptRoot 'Path.Common.ps1')

function Expand-NativeEncodedCommand([string]$Text) {
    # Scheduled workers and Terminal launches hide their script path in Base64.
    $expanded = $Text
    foreach ($match in [regex]::Matches($Text, '(?i)-e[a-z]*\s+"?([a-z0-9+/]{16,}={0,2})')) {
        try { $expanded += "`n" + [Text.Encoding]::Unicode.GetString([Convert]::FromBase64String($match.Groups[1].Value)) }
        catch [FormatException] { } # Not a PowerShell command. The literal text is still checked.
    }
    return $expanded
}

function Get-NativeSourceReferences([string]$StateDirectory) {
    # Text of everything that can start or resume work from a pinned revision.
    # An unreadable source of references must stop pruning, so nothing is caught.
    $files = @(Get-ChildItem -LiteralPath $StateDirectory -Filter '*.json' -File -Force -ErrorAction Stop | ForEach-Object FullName)
    $files += @((Join-Path $StateDirectory 'bin\cli-source.json'),
        (Join-Path $env:LOCALAPPDATA 'Microsoft\Windows Terminal\Fragments\Basaltwater\profiles.json'),
        (Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs\Basaltwater Development.lnk')) |
        Where-Object { [IO.File]::Exists($_) }
    foreach ($file in $files) {
        # Dropping NUL bytes exposes the UTF-16 strings in a shortcut as well.
        [Text.Encoding]::GetEncoding(28591).GetString([IO.File]::ReadAllBytes($file)).Replace("`0", '')
    }
    foreach ($task in @(Get-ScheduledTask -ErrorAction Stop)) {
        foreach ($action in @($task.Actions)) {
            foreach ($name in @('Execute', 'Arguments', 'WorkingDirectory')) {
                if ($action.PSObject.Properties[$name] -and $action.$name) { Expand-NativeEncodedCommand $action.$name }
            }
        }
    }
    foreach ($process in @(Get-CimInstance Win32_Process -Property CommandLine -ErrorAction Stop)) {
        if ($process.CommandLine) { Expand-NativeEncodedCommand $process.CommandLine }
    }
}

function Remove-NativeStaleSource([string]$StateDirectory, [ValidateRange(1, 100)][int]$Keep = 3,
                                  [ValidateRange(0, 3650)][int]$Days = 7) {
    $result = [pscustomobject]@{ Removed = 0; InUse = 0 }
    $state = [IO.Path]::GetFullPath($StateDirectory).TrimEnd('\')
    $root = Join-Path $state 'source'
    if (-not [IO.Directory]::Exists($root) -or (Find-NativeReparsePoint $root)) { return $result }
    $cutoff = [datetime]::UtcNow.AddDays(-$Days)
    $stale = @(Get-ChildItem -LiteralPath $root -Directory -Force -ErrorAction Stop |
        Where-Object { $_.Name -cmatch '\A[0-9a-f]{40}\z' -and -not ($_.Attributes -band [IO.FileAttributes]::ReparsePoint) } |
        Sort-Object CreationTimeUtc -Descending | Select-Object -Skip $Keep |
        Where-Object { $_.CreationTimeUtc -lt $cutoff })
    if ($stale.Count) {
        $references = (Get-NativeSourceReferences $state) -join "`n"
        foreach ($directory in $stale) {
            if ($references.IndexOf($directory.Name, [StringComparison]::OrdinalIgnoreCase) -ge 0) { continue }
            # Setup rejects a partly deleted revision, so retire its name first.
            # Windows refuses this rename while anything inside is open.
            try { [IO.Directory]::Move('\\?\' + $directory.FullName, '\\?\' + (Join-Path $state ('source-retired-' + $directory.Name))) }
            catch [IO.IOException], [UnauthorizedAccessException] { $result.InUse++ }
        }
    }
    # Also finishes a removal that an earlier setup could not complete.
    foreach ($directory in @(Get-ChildItem -LiteralPath $state -Directory -Force -ErrorAction Stop |
            Where-Object { $_.Name -cmatch '\Asource-retired-[0-9a-f]{40}\z' -and -not ($_.Attributes -band [IO.FileAttributes]::ReparsePoint) })) {
        try { [IO.Directory]::Delete('\\?\' + $directory.FullName, $true); $result.Removed++ }
        catch [IO.IOException], [UnauthorizedAccessException] { $result.InUse++ }
    }
    return $result
}

function Invoke-NativeSourceRetention([string]$StateDirectory) {
    # Housekeeping must never turn a completed setup into a failed one.
    try {
        $result = Remove-NativeStaleSource $StateDirectory
        if ($result.Removed) { Write-Host "  Removed $($result.Removed) old Basaltwater source revision(s)." }
        if ($result.InUse) { Write-Host "  Kept $($result.InUse) old source revision(s) that could not be removed. The next setup retries." }
    } catch {
        Write-Host "  [WARNING] Old Basaltwater source was not checked: $($_.Exception.Message)"
    }
}

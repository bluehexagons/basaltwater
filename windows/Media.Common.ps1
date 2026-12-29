<# Optional AV executables; installation never selects Python implicitly. #>
function Get-NativeMediaCommand([ValidateSet('ffmpeg','ffprobe')][string]$Name) {
    $saved = [Environment]::GetEnvironmentVariable(('BASALTWATER_' + $Name.ToUpperInvariant() + '_EXE'), 'User')
    if ($saved -and (Test-Path -LiteralPath $saved -PathType Leaf)) { return $saved }
    return Find-NativeMediaCommand $Name
}

function Find-NativeMediaCommand([ValidateSet('ffmpeg','ffprobe')][string]$Name) {
    $roots = @((Join-Path $env:LOCALAPPDATA 'Microsoft\WinGet'), (Join-Path $env:ProgramFiles 'WinGet'))
    $links = @($roots | ForEach-Object { Join-Path $_ "Links\$Name.exe" })
    foreach ($command in Get-Command ($Name + '.exe') -CommandType Application -All -ErrorAction SilentlyContinue) {
        # WinGet's symlink cannot be saved or used by the file analyzer.
        # Look for a regular executable without following the link.
        if ($command.Source -in $links -and
            ((Get-Item -LiteralPath $command.Source -Force).Attributes -band [IO.FileAttributes]::ReparsePoint)) { continue }
        return $command.Source
    }
    foreach ($directory in $roots) {
        $root = Join-Path $directory 'Packages'
        foreach ($package in Get-ChildItem -LiteralPath $root -Filter 'Gyan.FFmpeg_*' -Directory -ErrorAction SilentlyContinue) {
            $file = Get-ChildItem -LiteralPath $package.FullName -Filter ($Name + '.exe') -File -Recurse | Select-Object -First 1
            if ($file) { return $file.FullName }
        }
    }
    return $null
}

function Set-NativeMediaExecutable([string]$Name, [string]$Command) {
    $variable = 'BASALTWATER_' + $Name.ToUpperInvariant() + '_EXE'
    [Environment]::SetEnvironmentVariable($variable, $Command, 'User')
    Set-Item -LiteralPath ('Env:' + $variable) -Value $Command
}

function Get-NativeMediaProbe([string]$Command, [int]$TimeoutSeconds = 30) {
    return @{ Command = $Command; Arguments = '-version'; RequireOutput = $true; TimeoutSeconds = $TimeoutSeconds }
}

function Get-NativeMediaHealth {
    # Result holds a finished Get-NativeMediaProbe check when the caller ran it.
    param([ValidateSet('ffmpeg','ffprobe')][string]$Name, [string]$Command,
          [ValidateRange(1, 300)][int]$TimeoutSeconds = 30, $Result)
    $check = $Result
    if (-not $check) {
        $request = Get-NativeMediaProbe $Command $TimeoutSeconds
        $check = Invoke-NativeHealthProbe @request
    }
    if ($check.State -eq 'ok' -and $check.Detail -cnotmatch "\A$Name version \S+") {
        $check.State = 'failed'
        $check.Detail = "Expected $Name version information. Check the selected executable."
    }
    $check | Add-Member NoteProperty Name $Name -PassThru
}

function Install-NativeAvTools([switch]$Plan) {
    $commands = @{}
    foreach ($name in @('ffmpeg','ffprobe')) { $commands[$name] = Get-NativeMediaCommand $name }
    if ($Plan) {
        Write-Host 'AV tools: preserve discovered FFmpeg/ffprobe; install missing tools via exact WinGet Gyan.FFmpeg. Python remains optional.'
        return
    }
    if (-not $commands.ffmpeg -or -not $commands.ffprobe) {
        Ensure-WingetPackage Gyan.FFmpeg 'FFmpeg/ffprobe installation'
        Update-NativePath
    }
    if (-not (Get-Command Invoke-NativeHealthProbe -ErrorAction SilentlyContinue)) {
        . (Join-Path $PSScriptRoot 'WorkstationHealth.Common.ps1')
    }
    foreach ($name in @('ffmpeg','ffprobe')) {
        # Retain each original executable even when the other was missing.
        if (-not $commands[$name]) { $commands[$name] = Get-NativeMediaCommand $name }
        $command = $commands[$name]
        if (-not $command) { throw "$name is unavailable after AV setup" }
        Assert-NativeSkillPath $command
        $probe = Get-NativeMediaHealth $name $command
        if ($probe.State -ne 'ok') { throw "$name version probe failed: $($probe.Detail)" }
    }
    # Do not change either saved selection if the other executable fails validation.
    foreach ($name in @('ffmpeg','ffprobe')) { Set-NativeMediaExecutable $name $commands[$name] }
    Write-Host 'FFmpeg and ffprobe verified. WinGet manages Gyan.FFmpeg updates. Other installations retain their existing update owner.'
}

function Get-NativeMediaPython {
    $python = Get-Command python.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($python) {
        $check = Get-NativePythonHealth $python.Source
        if ($check.State -eq 'ok') { return $python.Source }
    }
    throw 'File media inspection requires optional Python 3.11+. Select -Python during setup, or invoke a chosen interpreter with -m lib.media_cli from the checkout.'
}

function Invoke-NativeMediaCli([string]$Source, [string[]]$Arguments) {
    . (Join-Path $Source 'windows\WorkstationHealth.Common.ps1')
    if ($Arguments.Count -and $Arguments[0] -eq 'doctor') {
        if ($Arguments.Count -gt 2 -or ($Arguments.Count -eq 2 -and $Arguments[1] -ne '--json')) {
            return Write-NativeToolResult @{} $false 'invalid_input' 'Usage: basaltw media doctor [--json]'
        }
        $checks = @(foreach ($name in @('ffmpeg','ffprobe')) {
            Get-NativeMediaHealth $name (Get-NativeMediaCommand $name)
        })
        return Write-NativeToolResult @{ checks = $checks } (-not @($checks | Where-Object State -ne 'ok').Count) `
            'media_check_failed' 'FFmpeg or ffprobe did not pass its executable check.'
    }
    if ($Arguments.Count -and $Arguments[0] -in @('--help','-h','help')) {
        Write-Host 'Usage: basaltw media INPUT --output NEW_DIRECTORY [--video N] [--audio N] [--max-mib 128] [--max-seconds 120] [--timeout 180]'
        Write-Host 'Optional Python 3.11+ is required only for file inspection. basaltw media doctor probes FFmpeg/ffprobe without Python.'
        return 0
    }
    $python = Get-NativeMediaPython
    foreach ($name in @('ffmpeg','ffprobe')) {
        $command = Get-NativeMediaCommand $name
        if ($command) { Set-Item -LiteralPath ('Env:BASALTWATER_' + $name.ToUpperInvariant() + '_EXE') -Value $command }
    }
    # The entrypoint uses only this checkout and the standard library. Ignore
    # project Python settings and site hooks, and leave the source read-only.
    & $python -I -S -B (Join-Path $Source 'scripts\inspect_media_windows.py') @Arguments | ForEach-Object { Write-Host $_ }
    return $LASTEXITCODE
}

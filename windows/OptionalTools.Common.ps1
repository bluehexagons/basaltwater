<# Optional Windows utilities. Setup and doctor use the same executable checks. #>
function Get-NativeUtilityPackages {
    [pscustomobject]@{ Option = 'ImageMagick'; Id = 'ImageMagick.ImageMagick'; Commands = @('magick') }
    [pscustomobject]@{ Option = 'RenderDoc'; Id = 'BaldurKarlsson.RenderDoc'; Commands = @('renderdoccmd', 'qrenderdoc') }
    [pscustomobject]@{ Option = 'ObsStudio'; Id = 'OBSProject.OBSStudio'; Commands = @('obs64') }
    [pscustomobject]@{ Option = 'Jq'; Id = 'jqlang.jq'; Commands = @('jq') }
}

function Get-NativeUtilityCommand([string]$Name) {
    $command = Get-NativeCommand "$Name.exe"
    if ($command) { return $command }
    $candidates = switch ($Name) {
        'magick' {
            foreach ($directory in Get-ChildItem -LiteralPath $env:ProgramFiles -Directory -Filter 'ImageMagick-*' -ErrorAction SilentlyContinue |
                     Sort-Object LastWriteTimeUtc -Descending) {
                Join-Path $directory.FullName 'magick.exe'
            }
        }
        'jq' {
            Join-Path $env:LOCALAPPDATA 'Microsoft\WinGet\Links\jq.exe'
            Join-Path $env:ProgramFiles 'WinGet\Links\jq.exe'
        }
        'obs64' { Join-Path $env:ProgramFiles 'obs-studio\bin\64bit\obs64.exe' }
        default { Join-Path $env:ProgramFiles "RenderDoc\$Name.exe" }
    }
    foreach ($path in $candidates) {
        if (Test-Path -LiteralPath $path -PathType Leaf) { return $path }
    }
}

function Get-NativeUtilityHealth([string]$Name, [int]$TimeoutSeconds = 30) {
    $command = Get-NativeUtilityCommand $Name
    if ($Name -in @('qrenderdoc', 'obs64')) {
        # Never start a GUI, open a capture session or initialize a profile.
        return [pscustomobject]@{ Name = $Name; Command = $command
            State = $(if ($command) { 'ok' } else { 'missing' })
            Detail = $(if ($command) { 'Desktop executable found. Launch and capture untested.' } else { "$Name.exe not found." }) }
    }
    $pattern = switch ($Name) {
        'magick' { '^Version: ImageMagick \d+\.' }
        'jq' { '^jq-\d+\.' }
        'renderdoccmd' { '^renderdoccmd (x64|x86) v\d+\.' }
    }
    $check = Invoke-NativeHealthProbe $command -Arguments '--version' -RequireOutput -TimeoutSeconds $TimeoutSeconds
    if ($check.State -eq 'ok' -and $check.Detail -notmatch $pattern) {
        $check.State = 'failed'
        $check.Detail = "Expected $Name version information. Check the executable on PATH."
    }
    $check | Add-Member NoteProperty Name $Name -PassThru
}

function Install-NativeUtilities($Packages, [switch]$Plan) {
    foreach ($package in $Packages) {
        Write-Host "      WinGet package: $($package.Id)"
        if ($Plan) { continue }
        Ensure-WingetPackage $package.Id "$($package.Option) installation"
        Update-NativePath
        foreach ($name in $package.Commands) {
            $check = Get-NativeUtilityHealth $name
            if ($check.State -ne 'ok') { throw "$name verification failed. $($check.Detail)" }
            if ($name -in @('magick', 'jq') -and -not (Get-NativeCommand "$name.exe")) {
                Add-NativeUserPath (Split-Path -Parent $check.Command)
            }
            Write-Host "  $name ($($check.Command)) $($check.Detail)"
        }
    }
}

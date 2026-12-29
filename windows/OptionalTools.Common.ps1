<# Optional Windows utilities. Setup and doctor use the same executable checks. #>
function Get-NativeUtilityPackages {
    [pscustomobject]@{ Option = 'ImageMagick'; Id = 'ImageMagick.ImageMagick'; Commands = @('magick') }
    [pscustomobject]@{ Option = 'RenderDoc'; Id = 'BaldurKarlsson.RenderDoc'; Commands = @('renderdoccmd', 'qrenderdoc') }
    [pscustomobject]@{ Option = 'ObsStudio'; Id = 'OBSProject.OBSStudio'; Commands = @('obs64') }
    [pscustomobject]@{ Option = 'Jq'; Id = 'jqlang.jq'; Commands = @('jq') }
    [pscustomobject]@{ Option = 'MaterialMaker'; Id = 'RodZill4.MaterialMaker'; Commands = @('material_maker') }
    [pscustomobject]@{ Option = 'Blender'; Id = 'BlenderFoundation.Blender'; Commands = @('blender') }
}

function Get-NativeMaterialMakerCommand {
    # WinGet records the actual destination even when the portable root is customized.
    $productCode = 'RodZill4.MaterialMaker_Microsoft.Winget.Source_8wekyb3d8bbwe'
    foreach ($hive in @('HKCU', 'HKLM')) {
        $key = "${hive}:\Software\Microsoft\Windows\CurrentVersion\Uninstall\$productCode"
        $location = Get-ItemPropertyValue -LiteralPath $key -Name InstallLocation -ErrorAction SilentlyContinue
        if ($location -isnot [string] -or -not [IO.Path]::IsPathRooted($location)) { continue }
        # Search the package folder and the single release directory inside the ZIP.
        $command = Get-ChildItem -LiteralPath $location -Filter 'material_maker.exe' -File -Depth 1 `
            -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($command) { return $command.FullName }
    }
}

function Get-NativeUtilityCommand([string]$Name) {
    if ($Name -eq 'material_maker') { return Get-NativeMaterialMakerCommand }
    $command = Get-NativeCommand "$Name.exe"
    if ($command) { return $command }
    $candidates = switch ($Name) {
        'magick' {
            foreach ($directory in Get-ChildItem -LiteralPath $env:ProgramFiles -Directory -Filter 'ImageMagick-*' -ErrorAction SilentlyContinue |
                     Sort-Object LastWriteTimeUtc -Descending) {
                Join-Path $directory.FullName 'magick.exe'
            }
        }
        'jq' { return Get-NativePortableCommand jq }
        'blender' {
            # The MSI uses one folder per feature version and does not change PATH.
            foreach ($directory in Get-ChildItem -LiteralPath (Join-Path $env:ProgramFiles 'Blender Foundation') `
                         -Directory -Filter 'Blender *' -ErrorAction SilentlyContinue |
                     Where-Object Name -match '\ABlender [0-9]{1,3}\.[0-9]{1,3}\z' |
                     Sort-Object { [version]$_.Name.Substring(8) } -Descending) {
                Join-Path $directory.FullName 'blender.exe'
            }
        }
        'obs64' { Join-Path $env:ProgramFiles 'obs-studio\bin\64bit\obs64.exe' }
        default { Join-Path $env:ProgramFiles "RenderDoc\$Name.exe" }
    }
    foreach ($path in $candidates) {
        if (Test-Path -LiteralPath $path -PathType Leaf) { return $path }
    }
}

function Get-NativeUtilityDesktopHealth($Name, $Command, $Product, $Library) {
    # Read version resources without loading the library or starting the GUI.
    $check = [pscustomobject]@{ Name = $Name; Command = $Command; InstalledVersion = $null
        State = 'missing'; Detail = "$Name.exe not found." }
    if (-not $Command) { return $check }
    $runtime = Join-Path (Split-Path -Parent $Command) $Library
    if (-not (Test-Path -LiteralPath $runtime -PathType Leaf)) {
        $check.Detail = "$Library is missing beside $Name.exe. Repair $Product."
        return $check
    }
    foreach ($path in @($Command, $runtime)) {
        $file = Split-Path -Leaf $path
        try {
            $info = (Get-Item -LiteralPath $path -ErrorAction Stop).VersionInfo
            if ($info.ProductName -ne $Product) { throw 'Unexpected product' }
            if ($path -eq $Command -and $info.ProductVersion -match '\Av?([0-9]{1,5}(?:\.[0-9]{1,5}){1,3})\z') {
                $check.InstalledVersion = $Matches[1]
            }
        } catch {
            $check.State = 'failed'
            $check.Detail = "Could not verify $file as part of $Product. Check PATH and repair the installation."
            return $check
        }
    }
    $check.State = 'ok'
    $version = if ($check.InstalledVersion) { $check.InstalledVersion } else { '(version unavailable)' }
    $check.Detail = "$Product $version executable and $Library found. Launch and capture untested."
    return $check
}

function Get-NativeUtilityProbe([string]$Name, [int]$TimeoutSeconds = 30) {
    # Desktop editors have no console version check; their files are inspected instead.
    if ($Name -in @('qrenderdoc', 'obs64', 'material_maker')) { return }
    return @{ Command = (Get-NativeUtilityCommand $Name); Arguments = '--version'; RequireOutput = $true; TimeoutSeconds = $TimeoutSeconds }
}

function Get-NativeUtilityHealth([string]$Name, [int]$TimeoutSeconds = 30, $Result) {
    # Result holds a finished Get-NativeUtilityProbe check when the caller ran it.
    $command = Get-NativeUtilityCommand $Name
    switch ($Name) {
        'qrenderdoc' { return Get-NativeUtilityDesktopHealth $Name $command 'RenderDoc' 'renderdoc.dll' }
        'obs64' { return Get-NativeUtilityDesktopHealth $Name $command 'OBS Studio' 'obs.dll' }
        'material_maker' {
            $state = if ($command) { 'ok' } else { 'missing' }
            $detail = if ($command) { 'WinGet Material Maker executable found. Editor launch untested.' }
                      else { 'WinGet Material Maker executable is missing. Check or repair RodZill4.MaterialMaker.' }
            return [pscustomobject]@{ Name = $Name; State = $state; Command = $command; Detail = $detail }
        }
    }
    $pattern = switch ($Name) {
        'magick' { '^Version: ImageMagick \d+\.' }
        'jq' { '^jq-\d+\.' }
        'renderdoccmd' { '^renderdoccmd (x64|x86) v\d+\.' }
        'blender' { '^Blender \d+\.\d+\.\d+' }
    }
    $check = $Result
    if (-not $check) {
        $request = Get-NativeUtilityProbe $Name $TimeoutSeconds
        $check = Invoke-NativeHealthProbe @request
    }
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

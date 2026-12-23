<# Opt-in live Blender qualification. Installs, removes and upgrades the real WinGet
   package. Use a disposable, elevated Windows machine that has no Blender. #>
[CmdletBinding()]
param([string]$EarlierVersion = '5.2.3')
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
$windows = Split-Path -Parent $PSScriptRoot
. (Join-Path $windows 'Bootstrap.Common.ps1')
. (Join-Path $windows 'AgentWorkstation.Common.ps1')
. (Join-Path $windows 'OptionalTools.Common.ps1')
$package = @(Get-NativeUtilityPackages | Where-Object Option -eq 'Blender')
$id = $package[0].Id
$root = Join-Path $env:ProgramFiles 'Blender Foundation'

function Assert-Blender([bool]$Condition, [string]$Message) { if (-not $Condition) { throw $Message } }

function Invoke-Winget([string[]]$Arguments) {
    # The refresh flags, limited to this package.
    & winget.exe @Arguments --id $id --exact --source winget --silent --disable-interactivity --accept-source-agreements
    if ($LASTEXITCODE -ne 0) { throw "winget $($Arguments[0]) failed (exit code $LASTEXITCODE)" }
}

function Get-InstalledBlender {
    $check = Get-NativeUtilityHealth blender
    Assert-Blender ($check.State -eq 'ok' -and $check.Detail -match '^Blender (\d+\.\d+\.\d+)') "Doctor rejected Blender: $($check.Detail)"
    $version = [version]$Matches[1]
    Write-Host "Doctor found Blender $version at $($check.Command)"
    return [pscustomobject]@{ Version = $version; Command = $check.Command }
}

function Test-BlenderRender([string]$Command) {
    $temporary = Join-Path ([IO.Path]::GetTempPath()) ('basaltwater-blender-' + [guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Path $temporary | Out-Null
    try {
        $script = Join-Path $temporary 'render.py'
        $image = Join-Path $temporary 'render.png'
        Set-Content -LiteralPath $script -Encoding ASCII -Value @(
            'import bpy, sys'
            'scene = bpy.context.scene'
            'scene.render.engine = "CYCLES"'
            'scene.cycles.device = "CPU"'
            'scene.cycles.samples = 4'
            'scene.render.resolution_x = scene.render.resolution_y = 64'
            'scene.render.image_settings.file_format = "PNG"'
            'scene.render.filepath = sys.argv[-1]'
            'bpy.ops.render.render(write_still=True)'
        )
        & $Command --background --factory-startup --python-exit-code 1 --python $script -- $image | Out-Host
        Assert-Blender ($LASTEXITCODE -eq 0) "Blender render failed (exit code $LASTEXITCODE)"
        Assert-Blender ((Test-Path -LiteralPath $image -PathType Leaf) -and (Get-Item -LiteralPath $image).Length -gt 100) 'Blender wrote no image'
    } finally { Remove-Item -LiteralPath $temporary -Recurse -Force }
}

& winget.exe --version
Assert-Blender ($LASTEXITCODE -eq 0) 'WinGet is unavailable'
Assert-Blender (-not (Get-NativeUtilityCommand blender) -and -not (Test-WingetPackageInstalled $id)) 'Blender is already installed. Use a disposable machine.'

Write-Host '== Fresh install through setup'
Install-NativeUtilities $package
$latest = Get-InstalledBlender
Install-NativeUtilities $package
Assert-Blender ((Get-InstalledBlender).Version -eq $latest.Version) 'A repeated setup changed Blender'
foreach ($scope in @('Machine', 'User')) {
    Assert-Blender ([Environment]::GetEnvironmentVariable('Path', $scope) -notlike '*Blender Foundation*') "Blender changed the $scope PATH"
}
Test-BlenderRender $latest.Command

Write-Host "== Upgrade from $EarlierVersion"
Assert-Blender ([version]$EarlierVersion -lt $latest.Version) 'Choose an earlier version than the current release'
Invoke-Winget @('uninstall')
Assert-Blender (-not (Get-NativeUtilityCommand blender)) 'Blender remained after removal'
Invoke-Winget @('install', '--version', $EarlierVersion, '--accept-package-agreements')
Install-NativeUtilities $package
Assert-Blender ((Get-InstalledBlender).Version -eq [version]$EarlierVersion) 'Setup replaced an installed version outside refresh'
Invoke-Winget @('upgrade', '--accept-package-agreements')
Assert-Blender ((Get-InstalledBlender).Version -eq $latest.Version) 'Upgrade did not reach the current release'
$installed = @(Get-ChildItem -LiteralPath $root -Filter 'blender.exe' -File -Recurse -Depth 1)
Assert-Blender ($installed.Count -eq 1) "Expected one Blender after the upgrade; found $($installed.FullName -join ', ')"
Write-Host 'Blender install and upgrade qualification passed.'

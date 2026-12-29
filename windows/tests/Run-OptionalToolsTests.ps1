<# Offline optional package checks. Never launch installers or desktop apps. #>
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
function Assert-True([bool]$Condition, [string]$Message) { if (-not $Condition) { throw $Message } }
$repo = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
. (Join-Path $repo 'windows\AgentWorkstation.Common.ps1')
. (Join-Path $repo 'windows\OptionalTools.Common.ps1')
. (Join-Path $repo 'windows\Cli.Common.ps1')
$saved = [pscustomobject]@{ Source = $repo; Revision = 'a' * 40; Profile = 'agent_windows'; Phase = 'complete'
    ImageMagick = $true; RenderDoc = $true; ObsStudio = $true; Jq = $true; MaterialMaker = $true; Blender = $true }
function Read-NativeCliSetup { return $script:saved }
# Native processes update the global exit code. A script-local mock would
# shadow subsequent real fixture failures when invoked by Run-NativeTests.
function powershell.exe { $script:Forwarded = @($args); $global:LASTEXITCODE = 0 }
$code = Invoke-NativeCli @('refresh','--dry-run','--imagemagick','--renderdoc','--obs-studio','--jq','--material-maker','--blender')
Assert-True ($code -eq 0 -and '-Plan' -in $script:Forwarded) 'Utility preview failed'
# Out-String wraps long records in Windows PowerShell and can split a JSON name.
$info = & { $null = Invoke-NativeCli @('info','--json') } 6>&1 | ForEach-Object { "$_" } | ConvertFrom-Json
foreach ($option in @('ImageMagick','RenderDoc','ObsStudio','Jq','MaterialMaker','Blender')) {
    Assert-True ("-$option" -in $script:Forwarded -and $info.$option) "CLI dropped $option"
}
$code = Invoke-NativeCli @('refresh','--dry-run','--obs')
Assert-True ($code -eq 0 -and '-ObsStudio' -in $script:Forwarded -and '-Jq' -notin $script:Forwarded) 'OBS alias changed other selections'

$originalLocal = $env:LOCALAPPDATA
$originalPrograms = $env:ProgramFiles
$temporary = Join-Path ([IO.Path]::GetTempPath()) ('basaltwater-utilities-' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $temporary | Out-Null
try {
    $env:LOCALAPPDATA = $temporary
    $env:ProgramFiles = Join-Path $temporary 'Program Files'
    $script:Packages = @()
    $script:Probes = @()
    $script:Paths = @()
    $script:Banners = @{ magick = 'Version: ImageMagick 7.1.2-37 Q16-HDRI'; jq = 'jq-1.8.2'; renderdoccmd = 'renderdoccmd x64 v1.47 built from fixture'; blender = 'Blender 5.10.1' }
    function Get-NativeCommand($Name) { return $null }
    function Get-NativeGitBash { return $null }
    function Get-NativePowerShell7 { return $null }
    function Update-NativePath { }
    function Add-NativeUserPath($Directory) { $script:Paths += $Directory }
    function Ensure-WingetPackage($Id, $Label) { $script:Packages += $Id }
    $materialProduct = 'Software\Microsoft\Windows\CurrentVersion\Uninstall\RodZill4.MaterialMaker_Microsoft.Winget.Source_8wekyb3d8bbwe'
    $materialLocations = @{}
    function Get-ItemPropertyValue {
        [CmdletBinding()]param($LiteralPath, $Name)
        Assert-True ($Name -eq 'InstallLocation') 'Unexpected registry value read'
        return $materialLocations[$LiteralPath]
    }
    $script:Products = @{
        'obs64.exe' = 'OBS Studio'; 'obs.dll' = 'OBS Studio'
        'qrenderdoc.exe' = 'RenderDoc'; 'renderdoc.dll' = 'RenderDoc'
    }
    $script:Versions = @{ 'obs64.exe' = '33.0.3'; 'qrenderdoc.exe' = 'v1.47' }
    function Get-Item {
        [CmdletBinding()]param($LiteralPath)
        $leaf = Split-Path -Leaf $LiteralPath
        if (-not $script:Products.ContainsKey($leaf)) { throw 'Unexpected metadata read' }
        return @{ VersionInfo = @{ ProductName = $script:Products[$leaf]; ProductVersion = $script:Versions[$leaf] } }
    }
    function Invoke-NativeHealthProbe {
        param($Command, $Arguments, $TimeoutSeconds, [switch]$RequireOutput, [switch]$Antigravity, [switch]$LLVM)
        if (-not $Command) { return [pscustomobject]@{ State = 'missing'; Detail = 'missing'; Command = $null } }
        $name = [IO.Path]::GetFileNameWithoutExtension($Command)
        Assert-True ($script:Banners.ContainsKey($name)) "Unexpected executable launched: $Command"
        Assert-True ($Arguments -eq '--version' -and $RequireOutput) "Unexpected version arguments for $name"
        $script:Probes += $name
        return [pscustomobject]@{ State = 'ok'; Detail = $script:Banners[$name]; Command = $Command }
    }
    # Doctor overlaps version checks. Route each one through the single-probe mock.
    function Invoke-NativeHealthProbes([object[]]$Requests) { foreach ($request in $Requests) { Invoke-NativeHealthProbe @request } }
    foreach ($path in @('Program Files\ImageMagick-7.1.2-Q16-HDRI\magick.exe','Program Files\RenderDoc\renderdoccmd.exe',
                        'Program Files\RenderDoc\renderdoc.dll','Program Files\obs-studio\bin\64bit\obs.dll',
                        'Program Files\RenderDoc\qrenderdoc.exe','Program Files\obs-studio\bin\64bit\obs64.exe','Microsoft\WinGet\Links\jq.exe',
                        'Program Files\Blender Foundation\Blender 5.9\blender.exe','Program Files\Blender Foundation\Blender 5.10\blender.exe',
                        'Program Files\Blender Foundation\Blender custom\blender.exe')) {
        New-Item -ItemType File -Path (Join-Path $temporary $path) -Force | Out-Null
    }
    $utilities = @(Get-NativeUtilityPackages)
    & {
        function Invoke-WindowsSetupSteps($Steps, [switch]$Plan) {
            Assert-True $Plan 'Expected a plan'
            & $Steps['Installing selected Windows utilities']
        }
        $planText = Invoke-NativeAgentSetup -Source $repo -AgentTool codex -RenderDoc -Jq -Plan 6>&1 | Out-String
        Assert-True ($planText -match 'BaldurKarlsson.RenderDoc' -and $planText -match 'jqlang.jq' -and
            $planText -notmatch 'ImageMagick|OBSProject|MaterialMaker|BlenderFoundation') 'Setup plan lost independent package selections'
        $planText = Invoke-NativeAgentSetup -Source $repo -AgentTool codex -MaterialMaker -Plan 6>&1 | Out-String
        Assert-True ($planText -match 'RodZill4\.MaterialMaker' -and
            $planText -notmatch 'ImageMagick|BaldurKarlsson|OBSProject|jqlang|BlenderFoundation') 'Material Maker plan selected unrelated packages'
        $planText = Invoke-NativeAgentSetup -Source $repo -AgentTool codex -Blender -Plan 6>&1 | Out-String
        Assert-True ($planText -match 'BlenderFoundation\.Blender' -and
            $planText -notmatch 'ImageMagick|BaldurKarlsson|OBSProject|jqlang|MaterialMaker') 'Blender plan selected unrelated packages'
    }
    Assert-True (-not ($script:Packages.Count + $script:Probes.Count + $script:Paths.Count)) 'Plan applied utility changes'
    $userMaterialKey = "HKCU:\$materialProduct"
    $machineMaterialKey = "HKLM:\$materialProduct"
    $materialLocations[$userMaterialKey] = Join-Path $temporary 'Portable apps [user]\Material Maker'
    $materialMaker = Join-Path $materialLocations[$userMaterialKey] 'material_maker_1_8_windows\material_maker.exe'
    New-Item -ItemType File -Path $materialMaker -Force | Out-Null
    Install-NativeUtilities $utilities
    Assert-True (($script:Packages -join ',') -ceq 'ImageMagick.ImageMagick,BaldurKarlsson.RenderDoc,OBSProject.OBSStudio,jqlang.jq,RodZill4.MaterialMaker,BlenderFoundation.Blender') 'Unexpected WinGet IDs'
    Assert-True (($script:Probes -join ',') -eq 'magick,renderdoccmd,jq,blender' -and $script:Paths.Count -eq 2) 'Unexpected CLI probes or PATH additions'
    $blenderRoot = Join-Path $env:ProgramFiles 'Blender Foundation'
    Assert-True ((Get-NativeUtilityCommand blender) -eq (Join-Path $blenderRoot 'Blender 5.10\blender.exe')) 'Blender folders sorted as text or accepted an unrelated folder'
    Remove-Item -LiteralPath (Join-Path $blenderRoot 'Blender 5.10\blender.exe')
    Assert-True ((Get-NativeUtilityCommand blender) -eq (Join-Path $blenderRoot 'Blender 5.9\blender.exe')) 'An empty newer folder hid the installed Blender'
    $jqPackage = 'Packages\jqlang.jq_Microsoft.Winget.Source_8wekyb3d8bbwe\jq.exe'
    $userJq = Join-Path $temporary "Microsoft\WinGet\$jqPackage"
    $machineJq = Join-Path $env:ProgramFiles "WinGet\$jqPackage"
    New-Item -ItemType File -Path $userJq,$machineJq -Force | Out-Null
    Assert-True ((Get-NativeUtilityCommand jq) -eq (Join-Path $temporary 'Microsoft\WinGet\Links\jq.exe')) 'Package overrode the jq link'
    Remove-Item -LiteralPath (Join-Path $temporary 'Microsoft\WinGet\Links\jq.exe')
    Assert-True ((Get-NativeUtilityCommand jq) -eq $userJq) 'Missing portable user jq without a WinGet link'
    Remove-Item -LiteralPath $userJq
    Assert-True ((Get-NativeUtilityCommand jq) -eq $machineJq) 'Missing portable machine jq without a WinGet link'
    Remove-Item -LiteralPath $machineJq
    New-Item -ItemType File -Path (Join-Path $temporary 'Microsoft\WinGet\Packages\jqlang.jq_unrelated\jq.exe') -Force | Out-Null
    Assert-True (-not (Get-NativeUtilityCommand jq)) 'Unrelated package supplied jq'
    & {
        . (Join-Path $repo 'windows\GameDevelopment.Common.ps1')
        $portable = @{ uv = 'astral-sh.uv'; fnm = 'Schniz.fnm'; ninja = 'Ninja-build.Ninja' }
        foreach ($name in $portable.Keys) {
            $path = Join-Path $temporary "Microsoft\WinGet\Packages\$($portable[$name])_Microsoft.Winget.Source_8wekyb3d8bbwe\$name.exe"
            New-Item -ItemType File -Path $path -Force | Out-Null
            $script:Banners[$name] = 'fixture version'
        }
        $selection = [pscustomobject]@{ Profile = 'agent_windows'; Phase = 'complete'; Revision = 'a' * 40
            Python = $true; NodeVersions = $true }
        function Add-NativeUserPath { throw 'Discovery changed PATH' }
        $health = Get-NativeWorkstationHealth $selection
        foreach ($name in @('uv','fnm')) {
            $check = $health.Checks | Where-Object Name -eq $name
            Assert-True ($check.State -eq 'ok' -and $check.Command -eq (Get-NativePortableCommand $name)) "Doctor missed portable $name"
        }
        Assert-True ((Get-NativeGameCommand ninja) -eq (Get-NativePortableCommand ninja) -and
            (Get-NativeGameCommand ninja)) 'Preflight missed portable Ninja'
        function Get-NativeCommand($Name) { if ($Name -eq 'ninja') { return 'C:\fixture\ninja.exe' } }
        Assert-True ((Get-NativeGameCommand ninja) -eq 'C:\fixture\ninja.exe') 'Portable package overrode PATH'
    }
    & {
        $fixture = Join-Path $temporary 'portable fixture.cmd'
        Set-Content -LiteralPath $fixture -Encoding ASCII -Value '@echo off','if "%1"=="--version" exit /b 0','exit /b 1'
        function Get-NativePortableCommand { return $fixture }
        $script:Paths = @()
        Ensure-NativeTool uv astral-sh.uv
        Assert-True ($script:Paths.Count -eq 1 -and $script:Paths[0] -eq $temporary) 'Setup missed verified portable directory'
        Set-Content -LiteralPath $fixture -Encoding ASCII -Value '@exit /b 7'
        $failed = $false
        try { Ensure-NativeTool fnm Schniz.fnm } catch { $failed = $_.Exception.Message -match 'version check failed \(exit code 7\)' }
        Assert-True ($failed -and $script:Paths.Count -eq 1) 'Setup added an unusable portable tool to PATH'
    }
    Assert-True ((Get-NativeUtilityHealth qrenderdoc).InstalledVersion -eq '1.47' -and
        (Get-NativeUtilityHealth obs64).InstalledVersion -eq '33.0.3') 'Desktop package versions not normalized'
    $script:Versions['obs64.exe'] = 'private fixture text'
    $check = Get-NativeUtilityHealth obs64
    Assert-True ($check.State -eq 'ok' -and $null -eq $check.InstalledVersion -and $check.Detail -notmatch 'private') 'Untrusted version leaked'
    $script:Products['obs.dll'] = 'unrelated product'
    Assert-True ((Get-NativeUtilityHealth obs64).State -eq 'failed') 'Wrong OBS runtime accepted'
    $script:Products['obs.dll'] = 'OBS Studio'
    Remove-Item -LiteralPath (Join-Path $env:ProgramFiles 'RenderDoc\renderdoc.dll')
    $check = Get-NativeUtilityHealth qrenderdoc
    Assert-True ($check.State -eq 'missing' -and $check.Detail -match 'renderdoc.dll') 'Missing RenderDoc runtime accepted'
    $script:Probes = @()
    $saved.Jq = $false
    Remove-Item -LiteralPath (Join-Path $temporary 'Program Files\RenderDoc\qrenderdoc.exe')
    $report = Get-NativeWorkstationHealth $saved -TimeoutSeconds 1
    Assert-True ('jq' -notin $report.Checks.Name -and ($script:Probes -join ',') -eq 'magick,renderdoccmd,blender') 'Doctor checked unselected tools'
    Assert-True (($report.Checks | Where-Object Name -eq 'qrenderdoc').State -eq 'missing' -and
        ($report.Checks | Where-Object Name -eq 'obs64').State -eq 'ok') 'Doctor missed partial RenderDoc or OBS discovery'
    $check = $report.Checks | Where-Object Name -eq 'material_maker'
    Assert-True ($check.State -eq 'ok' -and $check.Command -eq $materialMaker) 'Doctor missed the registered Material Maker executable'
    $machineMaterial = Join-Path $env:ProgramFiles 'WinGet\Packages\RodZill4.MaterialMaker_Microsoft.Winget.Source_8wekyb3d8bbwe'
    $machineMaterialExe = Join-Path $machineMaterial 'material_maker_1_7_windows\material_maker.exe'
    $materialLocations[$machineMaterialKey] = $machineMaterial
    New-Item -ItemType File -Path $machineMaterialExe -Force | Out-Null
    Assert-True ((Get-NativeUtilityHealth material_maker).Command -eq $materialMaker) 'Machine registration took precedence over user registration'
    Remove-Item -LiteralPath $materialMaker
    Assert-True ((Get-NativeUtilityHealth material_maker).Command -eq $machineMaterialExe) 'Doctor missed the machine installation with an obsolete user registration'
    Remove-Item -LiteralPath $machineMaterialExe
    New-Item -ItemType File -Path (Join-Path $temporary 'Microsoft\WinGet\Links\material_maker.exe') -Force | Out-Null
    Assert-True ((Get-NativeUtilityHealth material_maker).State -eq 'missing') 'Missing Material Maker executable passed verification'
    $script:Banners.jq = 'unrelated program'
    $failed = $false
    try { Install-NativeUtilities ($utilities | Where-Object Option -eq 'Jq') } catch { $failed = $_.Exception.Message -match 'jq verification failed' }
    Assert-True $failed 'Setup accepted the wrong CLI'
    Write-Host 'Windows optional utilities tests passed.'
} finally {
    $env:LOCALAPPDATA = $originalLocal
    $env:ProgramFiles = $originalPrograms
    $path = [IO.Path]::GetFullPath($temporary)
    if ([IO.Path]::GetDirectoryName($path) -ne [IO.Path]::GetTempPath().TrimEnd('\')) { throw 'Unsafe utility test cleanup path' }
    Remove-Item -LiteralPath $path -Recurse -Force
}

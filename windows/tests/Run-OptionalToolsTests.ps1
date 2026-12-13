<# Offline optional package checks. Never launch installers or desktop apps. #>
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
function Assert-True([bool]$Condition, [string]$Message) { if (-not $Condition) { throw $Message } }
$repo = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
. (Join-Path $repo 'windows\AgentWorkstation.Common.ps1')
. (Join-Path $repo 'windows\OptionalTools.Common.ps1')
. (Join-Path $repo 'windows\Cli.Common.ps1')
$saved = [pscustomobject]@{ Source = $repo; Revision = 'a' * 40; Profile = 'agent_windows'; Phase = 'complete'
    ImageMagick = $true; RenderDoc = $true; ObsStudio = $true; Jq = $true }
function Read-NativeCliSetup { return $script:saved }
function powershell.exe { $script:Forwarded = @($args); $script:LASTEXITCODE = 0 }
$code = Invoke-NativeCli @('refresh','--dry-run','--imagemagick','--renderdoc','--obs-studio','--jq')
Assert-True ($code -eq 0 -and '-Plan' -in $script:Forwarded) 'Utility preview failed'
$info = (& { $null = Invoke-NativeCli @('info','--json') } 6>&1 | Out-String) | ConvertFrom-Json
foreach ($option in @('ImageMagick','RenderDoc','ObsStudio','Jq')) {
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
    $script:Banners = @{ magick = 'Version: ImageMagick 7.1.2-37 Q16-HDRI'; jq = 'jq-1.8.2'; renderdoccmd = 'renderdoccmd x64 v1.47 built from fixture' }
    function Get-NativeCommand($Name) { return $null }
    function Get-NativeGitBash { return $null }
    function Get-NativePowerShell7 { return $null }
    function Update-NativePath { }
    function Add-NativeUserPath($Directory) { $script:Paths += $Directory }
    function Ensure-WingetPackage($Id, $Label) { $script:Packages += $Id }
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
    foreach ($path in @('Program Files\ImageMagick-7.1.2-Q16-HDRI\magick.exe','Program Files\RenderDoc\renderdoccmd.exe',
                        'Program Files\RenderDoc\renderdoc.dll','Program Files\obs-studio\bin\64bit\obs.dll',
                        'Program Files\RenderDoc\qrenderdoc.exe','Program Files\obs-studio\bin\64bit\obs64.exe','Microsoft\WinGet\Links\jq.exe')) {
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
            $planText -notmatch 'ImageMagick|OBSProject') 'Setup plan lost independent package selections'
    }
    Assert-True (-not ($script:Packages.Count + $script:Probes.Count + $script:Paths.Count)) 'Plan applied utility changes'
    Install-NativeUtilities $utilities
    Assert-True (($script:Packages -join ',') -ceq 'ImageMagick.ImageMagick,BaldurKarlsson.RenderDoc,OBSProject.OBSStudio,jqlang.jq') 'Unexpected WinGet IDs'
    Assert-True (($script:Probes -join ',') -eq 'magick,renderdoccmd,jq' -and $script:Paths.Count -eq 2) 'Unexpected CLI probes or PATH additions'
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
    Assert-True ('jq' -notin $report.Checks.Name -and ($script:Probes -join ',') -eq 'magick,renderdoccmd') 'Doctor checked unselected tools'
    Assert-True (($report.Checks | Where-Object Name -eq 'qrenderdoc').State -eq 'missing' -and
        ($report.Checks | Where-Object Name -eq 'obs64').State -eq 'ok') 'Doctor missed partial RenderDoc or OBS discovery'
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

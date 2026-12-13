<# Offline AV setup tests: package operations and persisted selections are mocked. #>
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
function Assert-True([bool]$Condition, [string]$Message) { if (-not $Condition) { throw $Message } }
$repo = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
. (Join-Path $repo 'windows\Media.Common.ps1')
foreach ($file in @('install.ps1', 'windows\Media.Common.ps1', 'windows\Cli.Common.ps1',
                    'windows\AgentWorkstation.Common.ps1', 'windows\WorkstationHealth.Common.ps1')) {
    $tokens = $null; $errors = $null
    $ast = [Management.Automation.Language.Parser]::ParseFile((Join-Path $repo $file), [ref]$tokens, [ref]$errors)
    Assert-True ($errors.Count -eq 0) "Syntax errors: $file $errors"
    if ($file -eq 'install.ps1') {
        Assert-True ('AvTools' -in @($ast.ParamBlock.Parameters | ForEach-Object { $_.Name.VariablePath.UserPath })) 'Installer lacks AV selection'
        $builder = $ast.Find({ param($node) $node -is [Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq 'Get-NativeOptionalArguments' }, $true)
        Invoke-Expression $builder.Extent.Text
    }
}
function Invoke-NativeAgentSetup { param([switch]$AvTools) }
Assert-True ((Get-NativeOptionalArguments ([pscustomobject]@{ AvTools = $true })).AvTools) 'Saved AV selection was not forwarded'
Assert-True ((Get-NativeOptionalArguments ([pscustomobject]@{})).Count -eq 0) 'Legacy state selected AV implicitly'
$script:Packages = @(); $script:Saved = @{}; $script:Probes = @(); $script:Paths = @()
$preinstalled = 'C:\preinstalled ' + [char]0x97f3
$script:Commands = @{ ffmpeg = "$preinstalled\ffmpeg.exe"; ffprobe = "$preinstalled\ffprobe.exe" }
function Get-NativeMediaCommand($Name) { return $script:Commands[$Name] }
function Assert-NativeSkillPath($Path) { $script:Paths += $Path }
function Update-NativePath { }
function Ensure-WingetPackage($PackageId, $Label) {
    $script:Packages += $PackageId
    $script:Commands.ffmpeg = 'C:\new\ffmpeg.exe'
    $script:Commands.ffprobe = 'C:\new\ffprobe.exe'
}
function Invoke-NativeHealthProbe($Command, $Arguments, [switch]$RequireOutput, $TimeoutSeconds) {
    Assert-True ($Arguments -eq '-version' -and $RequireOutput) 'Media probes need version output'
    $script:Probes += $Command
    $tool = [IO.Path]::GetFileNameWithoutExtension($Command)
    return [pscustomobject]@{ State = 'ok'; Detail = "$tool version 9.1-fixture" }
}
function Set-NativeMediaExecutable($Name, $Command) { $script:Saved[$Name] = $Command }
Install-NativeAvTools -Plan
Assert-True ($script:Packages.Count -eq 0 -and $script:Saved.Count -eq 0) 'Plan mutated setup'
Install-NativeAvTools
Assert-True ($script:Packages.Count -eq 0 -and $script:Saved.ffmpeg -like 'C:\preinstalled*') 'Preinstalled tools were replaced'
$script:Commands.ffprobe = $null
Install-NativeAvTools
Assert-True ($script:Packages.Count -eq 1 -and $script:Packages[0] -eq 'Gyan.FFmpeg') 'Missing tool did not select exact AV package'
Assert-True ($script:Saved.ffmpeg -ceq "$preinstalled\ffmpeg.exe" -and $script:Saved.ffprobe -eq 'C:\new\ffprobe.exe') 'Partial discovery replaced existing executable'
& {
    $script:Saved = @{}
    $script:Commands.ffprobe = $script:Commands.ffmpeg
    $rejected = $false
    try { Install-NativeAvTools } catch { $rejected = $_.Exception.Message -match 'ffprobe version probe failed' }
    Assert-True ($rejected -and $script:Saved.Count -eq 0) 'A mismatched probe allowed a partial AV configuration'
}
& {
    . (Join-Path $repo 'windows\WorkstationHealth.Common.ps1')
    $fixture = Join-Path ([IO.Path]::GetTempPath()) ('media-' + [guid]::NewGuid().ToString('N') + '.cmd')
    $previous = $env:FFREPORT
    try {
        $env:FFREPORT = 'file=fixture.log'
        Set-Content -LiteralPath $fixture -Encoding ASCII -Value '@echo off', 'if defined FFREPORT exit /b 1', 'echo ffmpeg version 9.1', 'exit /b 0'
        $check = Get-NativeMediaHealth ffmpeg $fixture
        Assert-True ($check.State -eq 'ok' -and $env:FFREPORT -eq 'file=fixture.log') 'FFREPORT was inherited or the caller environment changed'
    } finally {
        $env:FFREPORT = $previous
        Remove-Item -LiteralPath $fixture -Force -ErrorAction SilentlyContinue
    }
}
& {
    $aliasPath = 'C:\Users\fixture\AppData\Local\Microsoft\WindowsApps\python.exe'
    function Get-Command($Name, $CommandType, $ErrorAction) {
        Assert-True ($Name -eq 'python.exe' -and $CommandType -eq 'Application') 'Expected native Python discovery'
        return [pscustomobject]@{ Source = $aliasPath }
    }
    function Get-NativePythonHealth($Command) {
        Assert-True ($Command -eq $aliasPath) 'Media probed a different Python than it selected'
        return [pscustomobject]@{ State = $pythonState }
    }
    $pythonState = 'ok'
    Assert-True ((Get-NativeMediaPython) -eq $aliasPath) 'Working Python alias was refused'
    $pythonState = 'failed'
    $rejected = $false
    try { Get-NativeMediaPython | Out-Null } catch { $rejected = $_.Exception.Message -match 'Python 3\.11' }
    Assert-True $rejected 'Media accepted a failed Python check'
}
Write-Host 'Windows AV setup tests passed.'

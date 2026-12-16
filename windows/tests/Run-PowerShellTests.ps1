<# Bootstrap and typed process handoff tests; no package installation. #>
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
function Assert-True([bool]$Condition, [string]$Message) { if (-not $Condition) { throw $Message } }
$windows = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
. (Join-Path $windows 'AgentWorkstation.Common.ps1')
$temporary = Join-Path ([IO.Path]::GetTempPath()) ('basaltwater-shell-' + [guid]::NewGuid().ToString('N'))
$savedCapture = $env:BASALTWATER_SHELL_CAPTURE
New-Item -ItemType Directory -Path $temporary | Out-Null
try {
    & {
        $PSNativeCommandUseErrorActionPreference = $true
        $original = $env:GIT_CONFIG_GLOBAL
        try {
            $env:GIT_CONFIG_GLOBAL = Join-Path $temporary 'absent.gitconfig'
            $plan = Ensure-NativeGitSettings -Plan 6>&1 | Out-String
            Assert-True ($plan -match 'Enable Git core.longpaths' -and $PSNativeCommandUseErrorActionPreference) 'An unset Git key interrupted setup or changed native error handling'
        } finally { $env:GIT_CONFIG_GLOBAL = $original }
    }
    & {
        $original = @{}
        $project = @{ UV_PYTHON = '3.11'; UV_CONFIG_FILE = 'project.toml'; UV_PROJECT = 'project'
            UV_WORKING_DIR = 'work'; UV_CACHE_DIR = $temporary }
        function Mock-HostUv {
            Assert-True ($PWD.Path -eq [Environment]::SystemDirectory -and -not $env:UV_PYTHON -and
                -not $env:UV_CONFIG_FILE -and -not $env:UV_PROJECT -and -not $env:UV_WORKING_DIR -and
                $env:UV_CACHE_DIR -eq $temporary) 'Host uv inherited project overrides or lost its cache'
            if ($args[1] -eq 'install') { throw 'fixture failure' }
            return 'fixture bin'
        }
        Push-Location -LiteralPath $temporary
        try {
            foreach ($key in $project.Keys) {
                $original[$key] = [Environment]::GetEnvironmentVariable($key)
                Set-Item -LiteralPath "Env:$key" -Value $project[$key]
            }
            foreach ($action in 'dir', 'install') {
                try {
                    $result = Invoke-NativeHostCommand Mock-HostUv @('python', $action) -Uv
                    Assert-True ($action -eq 'dir' -and $result -eq 'fixture bin') 'Host uv lost output or hid failure'
                } catch { if ($action -ne 'install' -or $_.Exception.Message -ne 'fixture failure') { throw } }
                Assert-True ($PWD.Path -eq $temporary) 'Host uv changed the project directory'
                foreach ($key in $project.Keys) {
                    Assert-True ([Environment]::GetEnvironmentVariable($key) -eq $project[$key]) "Host uv changed $key"
                }
            }
        } finally {
            Pop-Location
            foreach ($key in $original.Keys) { Set-Item -LiteralPath "Env:$key" -Value $original[$key] }
        }
    }
    & {
        function Get-NativePowerShell7 { return $script:Available }
        function Ensure-Winget { $script:Winget++; 'WinGet repair output' }
        function Ensure-WingetPackage($package, $label, [switch]$AllowUpgrade) {
            Assert-True ($package -eq 'Microsoft.PowerShell' -and $AllowUpgrade) 'Bootstrap did not allow repair through a PowerShell upgrade'
            if ($script:InstallFails) { throw 'fixture package failure' }
            'Found PowerShell [Microsoft.PowerShell]'
            $script:Available = 'C:\PowerShell\pwsh.exe'
        }
        function Update-NativePath { $script:Paths++ }
        $script:Available = $null; $script:Winget = 0; $script:Paths = 0; $script:InstallFails = $false
        $output = & { $script:Shell = Ensure-NativePowerShell7 } 6>&1 | Out-String
        Assert-True ($script:Shell -is [string] -and $script:Shell -ceq 'C:\PowerShell\pwsh.exe' -and
            $script:Winget -eq 1) 'PowerShell bootstrap must return only the rediscovered executable path'
        Assert-True ($output -match 'Found PowerShell \[Microsoft\.PowerShell\]' -and
            $output -match 'WinGet repair output') 'PowerShell bootstrap hid WinGet progress'
        Ensure-NativePowerShell7 | Out-Null
        Assert-True ($script:Winget -eq 1 -and $script:Paths -eq 1) 'An available stable shell was unnecessarily installed'
        $script:Available = $null; $script:InstallFails = $true
        $caught = $false
        try { Ensure-NativePowerShell7 | Out-Null } catch { $caught = $_.Exception.Message -match 'package failure' }
        Assert-True $caught 'PowerShell installation failure was hidden'
    }
    & {
        function Test-NativePowerShell7Host { return $false }
        function Get-NativePowerShellCandidates { return @('C:\preview\pwsh.exe', 'C:\stable\pwsh.exe') }
        function Test-NativePowerShellExecutable($Path) { return $Path -like '*\stable\*' }
        Assert-True ((Get-NativePowerShell7) -eq 'C:\stable\pwsh.exe') 'Discovery selected an unverified/preview executable'
    }
    & {
        function Get-NativePowerShell7 { return 'C:\Program Files\WindowsApps\Microsoft.PowerShell_7.fixture\pwsh.exe' }
        function Test-NativePowerShellExecutable($Path) { return $script:AliasAvailable }
        $script:AliasAvailable = $true
        Assert-True ((Get-NativeInteractivePowerShell7) -eq (Join-Path $env:LOCALAPPDATA 'Microsoft\WindowsApps\pwsh.exe')) 'Interactive shell retained an expiring MSIX package path'
        $script:AliasAvailable = $false
        Assert-True ((Get-NativeInteractivePowerShell7) -eq (Get-NativePowerShell7)) 'Disabled alias hid a verified executable'
    }
    $fixture = Join-Path $temporary "installer & quote's.ps1"
    $env:BASALTWATER_SHELL_CAPTURE = Join-Path $temporary 'capture.json'
    Set-Content -LiteralPath $fixture -Encoding UTF8 -Value @'
param([switch]$NoReboot, [switch]$Node, [string[]]$AgentTool, [string]$StorageRoot, [int]$FixtureExit = 0)
@{ NoReboot = [bool]$NoReboot; Node = [bool]$Node; AgentTool = $AgentTool; StorageRoot = $StorageRoot } |
    ConvertTo-Json | Set-Content -LiteralPath $env:BASALTWATER_SHELL_CAPTURE -Encoding UTF8
[Console]::Error.WriteLine('fixture warning')
exit $FixtureExit
'@
    # Test the exact argv/serialization boundary with the available host; the
    # production discovery separately requires stable PS7.
    $hostExe = (Get-Process -Id $PID).Path
    $options = @{ NoReboot = [switch]$true; Node = [switch]$false; AgentTool = @('claude', 'opencode');
        StorageRoot = "F:\cache & quote's " + [char]0x03bb + '\' }
    Invoke-NativePowerShell7Installer $hostExe $fixture $options
    $record = Get-Content -LiteralPath $env:BASALTWATER_SHELL_CAPTURE -Raw | ConvertFrom-Json
    Assert-True ($record.NoReboot -and -not $record.Node -and ($record.AgentTool -join ',') -eq 'claude,opencode' -and
        $record.StorageRoot -eq $options.StorageRoot) 'PowerShell handoff changed explicit flags, arrays or literal paths'
    $options.FixtureExit = 19
    $failed = $false
    try { Invoke-NativePowerShell7Installer $hostExe $fixture $options } catch { $failed = $_.Exception.Message -match 'exit code 19' }
    Assert-True $failed 'PowerShell handoff hid child failure'
    $failed = $false
    try { Invoke-NativePowerShell7Installer (Join-Path $temporary 'missing.exe') $fixture $options 6>$null }
    catch { $failed = $_.Exception.Message -match 'missing\.exe|exit code -1' }
    Assert-True $failed 'PowerShell handoff reused a stale successful exit code after launch failed'
    Write-Host 'Native PowerShell bootstrap tests passed.'
} finally {
    $env:BASALTWATER_SHELL_CAPTURE = $savedCapture
    $resolved = [IO.Path]::GetFullPath($temporary)
    if (-not $resolved.StartsWith([IO.Path]::GetTempPath(), [StringComparison]::OrdinalIgnoreCase)) { throw 'Unsafe temporary cleanup' }
    Remove-Item -LiteralPath $resolved -Recurse -Force
}

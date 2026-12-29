<# Offline native game-tool tests. No vendor installers, registry or PATH writes. #>
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
function Assert-True([bool]$condition, [string]$message) { if (-not $condition) { throw $message } }
function Assert-Throws([scriptblock]$action, [string]$pattern) {
    $caught = $null
    try { & $action | Out-Null } catch { $caught = $_ }
    if (-not $caught -or $caught.Exception.Message -notmatch $pattern) { throw "Expected $pattern; received $caught" }
}
. (Join-Path $PSScriptRoot '..\GameDevelopment.Common.ps1')
. (Join-Path $PSScriptRoot '..\Bootstrap.Common.ps1')
$temporary = Join-Path ([IO.Path]::GetTempPath()) ('basaltwater-game-test-' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $temporary | Out-Null
try {
    & {
        $sdk = Join-Path $temporary 'SDK'
        function Get-ItemProperty { return [pscustomobject]@{ KitsRoot10 = $sdk } }
        Assert-True (-not (Test-NativeWindowsSdk)) 'Missing SDK was accepted'
        foreach ($file in @('Include\10.0.26100.0\um\Windows.h', 'Include\10.0.26100.0\shared\sdkddkver.h',
                            'Include\10.0.26100.0\ucrt\stdio.h', 'Lib\10.0.26100.0\um\x64\kernel32.lib',
                            'Lib\10.0.26100.0\ucrt\x64\ucrt.lib')) {
            $path = Join-Path $sdk $file
            New-Item -ItemType Directory -Path (Split-Path -Parent $path) -Force | Out-Null
            Set-Content -LiteralPath $path -Value 'fixture'
        }
        Assert-True (-not (Test-NativeWindowsSdk)) 'SDK without a resource compiler was accepted'
        $rc = Join-Path $sdk 'bin\10.0.26100.0\x64\rc.exe'
        New-Item -ItemType Directory -Path (Split-Path -Parent $rc) -Force | Out-Null
        Set-Content -LiteralPath $rc -Value 'fixture'
        Assert-True (Test-NativeWindowsSdk) 'Complete x64 SDK was not recognized'
    }
    & {
        $fakeVs = Join-Path $temporary 'fake VS'
        $launcher = Join-Path $fakeVs 'Common7\Tools\Launch-VsDevShell.ps1'
        New-Item -ItemType Directory -Path (Split-Path -Parent $launcher) -Force | Out-Null
        Set-Content -LiteralPath $launcher -Value @'
param($Arch, $HostArch, [switch]$SkipAutomaticLocation)
if ($Arch -ne 'amd64' -or $HostArch -ne 'amd64' -or -not $SkipAutomaticLocation) { throw 'Incorrect developer environment arguments' }
if ((Join-Path ${env:ProgramFiles(x86)} 'Microsoft Visual Studio\Installer') -notin @($env:PATH -split ';')) { throw 'Vendor vswhere lookup has no PATH entry' }
$env:VCPKG_ROOT = 'C:\VS\bundled-vcpkg'
'@
        function Get-NativeVisualStudio { return $fakeVs }
        function Test-NativeWindowsSdk { return $true }
        function Get-NativeCommand { return 'mock-cl.exe' }
        $savedVcpkg = [Environment]::GetEnvironmentVariable('VCPKG_ROOT', 'Process')
        $savedDeveloperPath = $env:PATH
        try {
            foreach ($prior in @($null, 'F:\project vcpkg')) {
                [Environment]::SetEnvironmentVariable('VCPKG_ROOT', $prior, 'Process')
                Enter-NativeGameDevEnvironment
                # Framework and modern .NET expose an unset variable as null or
                # empty respectively. Both mean no project selection; compare
                # nonempty selections exactly, including case and spaces.
                Assert-True ([string][Environment]::GetEnvironmentVariable('VCPKG_ROOT', 'Process') -ceq [string]$prior) 'Developer environment replaced project vcpkg selection'
            }
        } finally {
            [Environment]::SetEnvironmentVariable('VCPKG_ROOT', $savedVcpkg, 'Process')
            $env:PATH = $savedDeveloperPath
        }
    }
    & {
        function Get-NativeVisualStudio { return $script:VisualStudio }
        function Test-NativeWindowsSdk { return $script:Sdk }
        function Test-Path { return $script:Vswhere }
        function Clear-StaleWingetDownloads { }
        function winget.exe {
            if ($args[0] -eq 'list') {
                $global:LASTEXITCODE = 0x8A150014
                return
            }
            if ($args[0] -eq 'upgrade') {
                Assert-True ($args -contains '--all') 'Expected bulk maintenance'
                $global:LASTEXITCODE = -1978335188
                return
            }
            Assert-True ($args[0] -eq 'install' -and $args[2] -eq 'Microsoft.VisualStudio.2022.BuildTools' -and
                $args -contains '--no-upgrade') 'Expected a missing-only compiler package install'
            $script:Installs++
            Assert-True ($args[-2] -eq '--override' -and $args[-1] -match '--wait' -and $args[-1] -match '--norestart' -and
                $args[-1] -match '--add Microsoft.VisualStudio.Workload.VCTools --includeRecommended') 'Missing compiler/SDK workload or reboot control'
            if ($script:CompleteInstall -and $script:InstallExit -eq 0) {
                $script:VisualStudio = 'C:\VS'
                $script:Sdk = $true
            }
            $global:LASTEXITCODE = $script:InstallExit
        }
        $script:VisualStudio = $null; $script:Sdk = $false; $script:Vswhere = $false
        $script:Installs = 0; $script:CompleteInstall = $true; $script:InstallExit = 0
        Ensure-NativeCppTools -Plan
        Assert-True ($script:Installs -eq 0) 'Compiler plan installed a workload'
        Ensure-NativeCppTools
        Assert-True ($script:Installs -eq 1) 'Fresh compiler/SDK skipped installation'
        $warning = Update-WingetPackages 6>$null 3>&1
        Assert-True ($warning.Message -match 'completed with failures') 'Bulk upgrade failure was lost'
        # On the reported workstation, WinGet cancelled the bulk update and
        # Visual Studio still passed discovery. Reuse it without another prompt.
        $script:InstallExit = 0x8A150006
        Ensure-NativeCppTools
        Assert-True ($script:Installs -eq 1) 'A usable compiler/SDK triggered another update after the bulk pass'

        # A failed required install still stops setup with the recovery detail.
        $script:VisualStudio = $null; $script:Sdk = $false; $script:CompleteInstall = $false
        Assert-Throws { Ensure-NativeCppTools } '0x8A150006.*1602.*UAC'
        foreach ($script:InstallExit in @(1223, 1602, 0x800704C7, 0x80070642, 0x8A15010C)) {
            Assert-Throws { Ensure-NativeCppTools } 'was cancelled .*UAC'
        }
        $script:InstallExit = 0
        Assert-Throws { Ensure-NativeCppTools } 'incomplete'
        $script:InstallExit = 3010
        Assert-Throws { Ensure-NativeCppTools } 'requires a Windows restart'
        $script:Vswhere = $true
        $fakeVswhere = Join-Path $temporary 'vswhere.cmd'
        Set-Content -LiteralPath $fakeVswhere -Value "@echo off`r`necho C:\existing VS`r`nexit /b 0" -Encoding ASCII
        function Join-Path { return $fakeVswhere }
        $before = $script:Installs
        Assert-Throws { Ensure-NativeCppTools } 'Complete the existing'
        Assert-True ($before -eq $script:Installs) 'Partial existing Visual Studio was overwritten'
    }
    & {
        function Get-PSDrive { return @{ Free = $script:Free } }
        $script:Free = 25GB
        Assert-NativeGameSpace
        $script:Free = 25GB - 1
        Assert-Throws { Assert-NativeGameSpace } 'at least 25 GiB'
        function Get-PSDrive($Name) { return @{ Free = $(if ($Name -eq 'F') { 25GB } else { $script:Free }) } }
        $script:Free = 15GB
        Assert-NativeGameSpace 'F:\development'
        $script:Free = 15GB - 1
        Assert-Throws { Assert-NativeGameSpace 'F:\development' } 'at least 15 GiB'
    }
    & {
        $script:Missing = ''; $script:ReadySdk = $true
        function Get-NativeVisualStudio { return 'F:\VS' }
        function Test-NativeWindowsSdk { return $script:ReadySdk }
        function Get-NativeGameDirectories { return (Join-Path $temporary 'vendor discovery') }
        function Get-NativeShaderDirectories { return (Join-Path $temporary 'shader discovery') }
        function Get-NativeCommand($name) { if ($name -ne $script:Missing) { return "mock-$name.exe" } }
        Assert-True (Test-NativeGameToolsPresent -GameDev -ShaderTools) 'Complete installed tooling was not recognized for reconciliation'
        $script:Missing = 'clang-tidy'
        Assert-True (-not (Test-NativeGameToolsPresent -GameDev)) 'Missing selected analyzer bypassed installation space checks'
        Assert-True (Test-NativeGameToolsPresent -ShaderTools) 'Unselected game tooling blocked shader-only reconciliation'
        $vendor = Join-Path $temporary 'vendor discovery'
        New-Item -ItemType Directory -Path $vendor | Out-Null
        foreach ($name in @('7z', 'cmake', 'ctest', 'clang', 'clang-format', 'clang-tidy', 'llvm-symbolizer')) {
            $script:Missing = $name
            Set-Content -LiteralPath (Join-Path $vendor "$name.exe") -Value 'fixture'
            Assert-True (Test-NativeGameToolsPresent -GameDev) "Installed $name outside PATH triggered installation space requirements"
        }
        function Add-NativeUserPath { throw 'Discovery changed PATH' }
        function Ensure-WingetPackage { throw 'Discovery installed a package' }
        $script:Missing = '7z'
        Assert-True (Test-NativeGameToolsPresent -GameDev) 'Vendor-only tool was not reusable without installation'
        $script:ReadySdk = $false
        Assert-True (-not (Test-NativeGameToolsPresent -GameDev)) 'Missing SDK bypassed installation space checks'
    }
    & {
        $script:Packages = @(); $script:Checks = @(); $script:Updates = 0; $script:Cpp = 0
        $script:Missing = ''; $script:Broken = ''; $script:Shader = 'glslangValidator'
        function Ensure-NativeCppTools { param([switch]$Plan, $StorageRoot) $script:Cpp++ }
        $script:MachineSdk = 'C:\fixture sdk\1'; $script:SideBySide = @()
        function Get-NativeMachineShaderSdk { return $script:MachineSdk }
        function Merge-NativePath([string[]]$Paths) { return $Paths -join ';' }
        function Ensure-WingetPackage($Id, $Label, [switch]$SideBySide) {
            $script:Packages += $Id
            if ($SideBySide) { $script:SideBySide += $Id }
            if ($Id -eq 'KhronosGroup.VulkanSDK') { $script:Shader = $script:NewShader; $script:MachineSdk = $script:NewSdk }
        }
        function Update-NativePath { $script:Updates++ }
        function Add-NativeUserPath { throw 'Unexpected PATH change' }
        function Get-NativeGameDirectories { return (Join-Path $temporary 'empty') }
        function Get-NativeCommand($Name) {
            if ($Name -eq $script:Missing) { return $null }
            if ($Name -like 'glslang*' -and $Name -ne $script:Shader) { return $null }
            return 'Mock-GameVersion'
        }
        function Mock-GameVersion {
            $script:Checks += "$name $args"
            if ($name -eq '7z') { ''; '7-Zip fixture version'; ''; 'Formats:'; 'fixture format' }
            $global:LASTEXITCODE = if ($name -eq $script:Broken) { 7 } else { 0 }
        }
        $planText = Install-NativeGameTools -GameDev -Plan 6>&1 | Out-String
        Assert-True ($script:Packages.Count -eq 0 -and $script:Updates -eq 0 -and $script:Checks.Count -eq 0) 'Plan applied changes'
        Assert-True ([regex]::Matches($planText, 'Kitware\.CMake|LLVM\.LLVM').Count -eq 2 -and
            $planText -notmatch 'VulkanSDK') 'Game plan repeated packages or selected the optional SDK'
        $versions = Install-NativeGameTools -GameDev
        Assert-True (($versions -join '|') -eq '7-Zip fixture version') 'Setup printed the whole 7-Zip format list or lost its version'
        Assert-True (($script:Packages -join ',') -eq 'Kitware.CMake,Ninja-build.Ninja,LLVM.LLVM,7zip.7zip' -and
            $script:Updates -eq 4) 'Game packages were not reconciled once each'
        Assert-True (($script:Checks -join ',') -eq ('cmake --version,ctest --version,ninja --version,clang --version,' +
            'clang-format --version,clang-tidy --version,llvm-symbolizer --version,7z i')) 'Incorrect command probes'
        $originalPath = $env:PATH; $originalSdk = $env:VULKAN_SDK
        try {
            # An unchanged SDK keeps a caller's own selection. A new one replaces it for this run.
            $env:VULKAN_SDK = 'C:\caller sdk'; $script:NewShader = 'glslang'; $script:NewSdk = $script:MachineSdk
            Install-NativeGameTools -ShaderTools
            Assert-True ($env:VULKAN_SDK -eq 'C:\caller sdk' -and $env:PATH -ceq $originalPath) 'An unchanged SDK replaced the caller environment'
            $script:NewSdk = 'C:\fixture sdk\2'
            Install-NativeGameTools -ShaderTools
            Assert-True ($env:VULKAN_SDK -eq 'C:\fixture sdk\2' -and $env:PATH -ceq "C:\fixture sdk\2\Bin;$originalPath") 'Setup kept checking the previous SDK'
        } finally { $env:PATH = $originalPath; $env:VULKAN_SDK = $originalSdk }
        Assert-True (($script:SideBySide -join ',') -eq 'KhronosGroup.VulkanSDK,KhronosGroup.VulkanSDK') 'Only the SDK may install beside its previous release'
        foreach ($script:NewShader in @('glslang', 'glslangValidator')) {
            Install-NativeGameTools -ShaderTools
            Assert-True ($script:Cpp -eq 2 -and $script:Packages[-1] -eq 'KhronosGroup.VulkanSDK' -and
                $script:Checks[-1] -eq "$script:NewShader --version") 'Shader setup used the old SDK or changed compiler selection'
        }
        foreach ($script:Broken in @('clang-tidy', '7z')) {
            Assert-Throws { Install-NativeGameTools -GameDev } "$script:Broken version check failed"
        }
        $script:Broken = ''
        $script:Missing = 'ctest'
        Assert-Throws { Install-NativeGameTools -GameDev } 'ctest is unavailable after'
    }
    & {
        . (Join-Path $PSScriptRoot '..\DevelopmentStorage.Common.ps1')
        $script:FileSystem = 'NTFS'; $script:Health = 'Healthy'; $script:Mounted = $true; $script:StorageWrites = @{}
        function Get-Volume { if ($script:Mounted) { return @{ FileSystem = $script:FileSystem; HealthStatus = $script:Health } } }
        function Set-NativeStorageVariable($name, $path) { $script:StorageWrites[$name] = $path }
        $root = Join-Path $temporary 'development storage'
        foreach ($invalid in @('relative\path', '\\server\share', 'C:\', 'C:\NUL', 'C:\cache:stream')) {
            Assert-Throws { Resolve-NativeStorageRoot $invalid } 'StorageRoot'
        }
        $script:FileSystem = 'exFAT'
        Assert-Throws { Resolve-NativeStorageRoot $root } 'NTFS'
        $script:FileSystem = 'NTFS'
        $script:Health = 'Unhealthy'
        Assert-Throws { Set-NativeDevelopmentStorage $root } 'healthy mounted NTFS'
        $script:Health = 'Healthy'; $script:Mounted = $false
        Assert-Throws { Set-NativeDevelopmentStorage $root } 'healthy mounted NTFS'
        $script:Mounted = $true
        Set-NativeDevelopmentStorage $root -Plan
        Assert-True ($script:StorageWrites.Count -eq 0 -and -not (Test-Path -LiteralPath $root)) 'Storage plan wrote directories/environment'
        Set-NativeDevelopmentStorage $root
        Assert-True ($script:StorageWrites.Count -eq 8 -and
            $script:StorageWrites.FNM_DIR -eq (Join-Path $root 'node') -and
            $script:StorageWrites.TEMP -eq (Join-Path $root 'temp') -and
            $script:StorageWrites.TMP -eq (Join-Path $root 'temp')) 'Storage selection lost runtime/cache/temp paths'
        Assert-True (Test-Path -LiteralPath (Join-Path $root 'repos') -PathType Container) 'New workspace root was not prepared'
        function Get-NativeStorageVariable($name) { return $script:StorageWrites[$name] }
        Assert-NativeDevelopmentStorage $root
        $script:StorageWrites.Remove('GOCACHE')
        Assert-Throws { Assert-NativeDevelopmentStorage $root } 'storage variable GOCACHE'
        $script:StorageWrites.GOCACHE = 'C:\wrong-cache'
        Assert-Throws { Assert-NativeDevelopmentStorage $root } 'storage variable GOCACHE'
        $script:StorageWrites.GOCACHE = Join-Path $root 'cache\go-build'
        Remove-Item -LiteralPath (Join-Path $root 'cache\go-build')
        Assert-Throws { Assert-NativeDevelopmentStorage $root } 'directory is missing'
        Assert-True (-not (Test-Path -LiteralPath (Join-Path $root 'cache\go-build'))) 'Storage health repaired a missing directory'
        $linked = Join-Path $root 'linked'
        New-Item -ItemType Junction -Path $linked -Target $temporary | Out-Null
        try { Assert-Throws { Resolve-NativeStorageRoot (Join-Path $linked 'outside') } 'junctions/symlinks' }
        finally { [IO.Directory]::Delete($linked) }
    }
    Write-Host 'Native game development tests passed.'
} finally {
    $resolved = [IO.Path]::GetFullPath($temporary)
    $tempRoot = [IO.Path]::GetFullPath([IO.Path]::GetTempPath()).TrimEnd('\') + '\'
    if (-not $resolved.StartsWith($tempRoot, [StringComparison]::OrdinalIgnoreCase)) { throw 'Unsafe game-test cleanup path' }
    Remove-Item -LiteralPath $resolved -Recurse -Force
}

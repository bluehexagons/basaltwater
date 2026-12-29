<# Offline native coding setup tests. Packages, providers and registry writes are mocked. #>
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
function Assert-True([bool]$condition, [string]$message) { if (-not $condition) { throw $message } }
function Assert-Throws([scriptblock]$action, [string]$pattern) {
    $caught = $null
    try { & $action | Out-Null } catch { $caught = $_ }
    if (-not $caught -or $caught.Exception.Message -notmatch $pattern) { throw "Expected failure: $pattern; received: $caught" }
}
$repo = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..\..')).Path
# Skill delivery checks real ancestor ACLs, so keep the fake home on the
# account's local profile even when TEMP is redirected to another volume.
$fixtureRoot = [Environment]::GetFolderPath('LocalApplicationData')
$temporary = Join-Path $fixtureRoot ('basaltwater-agent-test-' + [guid]::NewGuid().ToString('N'))
$savedProfile = $env:USERPROFILE
$savedLocal = $env:LOCALAPPDATA
$savedAppData = $env:APPDATA
$savedPath = $env:PATH
$savedTemp = $env:TEMP
$savedTmp = $env:TMP
New-Item -ItemType Directory -Path $temporary | Out-Null
try {
    $env:TEMP = Join-Path $temporary 'temp'
    $env:TMP = $env:TEMP
    New-Item -ItemType Directory -Path $env:TEMP | Out-Null
    . (Join-Path $repo 'windows\Bootstrap.Common.ps1')
    . (Join-Path $repo 'windows\AgentWorkstation.Common.ps1')
    # Cross a real native argv boundary: function mocks do not model PS 5.1 quoting.
    $python = Get-Command python.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $python -or $python.Source -match '\\WindowsApps\\') { throw 'Native argument tests require an installed Python on PATH' }
    $argvProbe = Join-Path $temporary 'native argv.py'
    Set-Content -LiteralPath $argvProbe -Encoding UTF8 -Value "from __future__ import annotations`nimport json, sys`nprint(json.dumps(sys.argv[1:]))"
    foreach ($override in @('--wait --installPath "F:\coding with spaces\tools\vs2022"',
                            '--wait --path cache="F:\cache with spaces"')) {
        $nativeArgs = @('--override', (ConvertTo-WingetOverride $override))
        $received = & $python.Source $argvProbe @nativeArgs | ConvertFrom-Json
        Assert-True ($LASTEXITCODE -eq 0 -and $received.Count -eq 2 -and
            $received[0] -eq '--override' -and $received[1] -eq $override) 'WinGet vendor override changed across the native argv boundary'
    }
    $invalidCatalog = Join-Path $temporary 'invalid catalog'
    New-Item -ItemType Directory -Path (Join-Path $invalidCatalog 'windows') -Force | Out-Null
    $catalogPath = Join-Path $invalidCatalog 'windows\agent-skills.json'
    foreach ($catalog in @(
        @{ version = 1; skills = @('..\outside') },
        @{ version = 1; skills = @('Basaltwater-example') },
        @{ version = 1; skills = @('basaltwater-example', 'basaltwater-example') },
        @{ version = 1; skills = @() }
    )) {
        $catalog | ConvertTo-Json | Set-Content -LiteralPath $catalogPath -Encoding UTF8
        Assert-Throws { Get-NativeAgentSkillNames $invalidCatalog } 'Invalid native|Duplicate native'
    }
    $tokens = $null; $errors = $null
    $installerAst = [System.Management.Automation.Language.Parser]::ParseFile(
        (Join-Path $repo 'install.ps1'), [ref]$tokens, [ref]$errors)
    $extractor = $installerAst.Find({ param($node)
        $node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq 'Expand-SourceArchive'
    }, $true)
    Invoke-Expression $extractor.Extent.Text
    $optionBuilder = $installerAst.Find({ param($node)
        $node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq 'Get-NativeOptionalArguments'
    }, $true)
    Invoke-Expression $optionBuilder.Extent.Text
    & {
        function Invoke-NativeAgentSetup { param($Source, $AgentTool, [switch]$Node, [switch]$Python, [switch]$Go) }
        $legacy = [pscustomobject]@{ NodeVersions = $false; GameDev = $false; ShaderTools = $false; Godot = $false; StorageRoot = '' }
        Assert-True ((Get-NativeOptionalArguments $legacy).Count -eq 0) 'Older pinned helpers received unsupported defaults'
        $legacy.GameDev = $true
        Assert-Throws { Get-NativeOptionalArguments $legacy } 'Pinned source lacks GameDev'
        $legacy.GameDev = $false
        $legacy | Add-Member -NotePropertyName Sunshine -NotePropertyValue $true
        Assert-Throws { Get-NativeOptionalArguments $legacy } 'Pinned source lacks Sunshine'
    }
    Add-Type -AssemblyName System.IO.Compression, System.IO.Compression.FileSystem
    $unsafeZip = Join-Path $temporary 'unsafe.zip'
    $zip = [IO.Compression.ZipFile]::Open($unsafeZip, [IO.Compression.ZipArchiveMode]::Create)
    try { $zip.CreateEntry('../outside.txt') | Out-Null } finally { $zip.Dispose() }
    Assert-Throws { Expand-SourceArchive $unsafeZip (Join-Path $temporary 'extract') } 'Unsafe source archive entry'
    Assert-True (-not (Test-Path -LiteralPath (Join-Path $temporary 'outside.txt'))) 'Archive escaped the extraction directory'
    $env:USERPROFILE = Join-Path $temporary 'user with spaces'
    $env:LOCALAPPDATA = Join-Path $env:USERPROFILE 'AppData\Local'
    $env:APPDATA = Join-Path $env:USERPROFILE 'AppData\Roaming'
    New-Item -ItemType Directory -Path $env:LOCALAPPDATA -Force | Out-Null
    $env:PATH = 'C:\transient-provider'
    Update-NativePath
    Assert-True ($env:PATH.StartsWith('C:\transient-provider;')) 'PATH refresh dropped the invoking provider'
    $firstPath = $env:PATH
    Update-NativePath
    Assert-True ($env:PATH -eq $firstPath) 'Repeated PATH refresh accumulated duplicate entries'
    $merged = Merge-NativePath @($null, '', 'C:\transient;C:\bin;C:\bin\;c:/BIN;;""', '"C:\tools with spaces";C:\tools with spaces')
    Assert-True ($merged -eq 'C:\transient;C:\bin;"C:\tools with spaces"') 'PATH merge changed priority or retained equivalent Windows entries'
    $merged = Merge-NativePath @('%SystemRoot%\System32', (Join-Path $env:SystemRoot 'system32'))
    Assert-True ($merged -eq (Join-Path $env:SystemRoot 'System32')) 'PATH merge did not expand variables before deduplicating'
    $env:PATH = $savedPath

    & {
        # The account's own entries must survive as written, in the same value type.
        $script:PathNotices = 0
        function Send-NativeEnvironmentChange { $script:PathNotices++ }
        function Open-NativeUserEnvironment {
            $key = [pscustomobject]@{}
            $key | Add-Member ScriptMethod GetValue { param($Name, $Default, $Options)
                if ($Name -ne 'Path' -or [string]$Options -ne 'DoNotExpandEnvironmentNames') { throw 'PATH was read with expansion' }
                return $script:SavedUserPath
            }
            $key | Add-Member ScriptMethod GetValueKind { param($Name) return $script:SavedUserPathKind }
            $key | Add-Member ScriptMethod SetValue { param($Name, $Value, $Kind)
                if ($Name -ne 'Path') { throw 'Another account variable was changed' }
                $script:SavedUserPath = $Value; $script:SavedUserPathKind = $Kind; $script:PathWrites++
            }
            $key | Add-Member ScriptMethod Dispose { $script:PathKeysClosed++ }
            return $key
        }
        try {
            foreach ($kind in @([Microsoft.Win32.RegistryValueKind]::ExpandString, [Microsoft.Win32.RegistryValueKind]::String)) {
                $script:PathWrites = 0; $script:PathNotices = 0; $script:PathKeysClosed = 0
                $script:SavedUserPath = '%USERPROFILE%\bin;C:\kept;;%SystemRoot%\fixture\'
                $script:SavedUserPathKind = $kind
                Add-NativeUserPath 'C:\added tools'
                Assert-True ($script:SavedUserPath -ceq 'C:\added tools;%USERPROFILE%\bin;C:\kept;%SystemRoot%\fixture\' -and
                    $script:SavedUserPathKind -eq $kind) 'Saving PATH expanded or retyped existing account entries'
                Assert-True ($script:PathWrites -eq 1 -and $script:PathNotices -eq 1) 'PATH change was not saved and announced once'
                Add-NativeUserPath 'c:\Added Tools\'
                Add-NativeUserPath (Join-Path $env:SystemRoot 'fixture')
                Assert-True ($script:PathWrites -eq 1 -and $script:PathNotices -eq 1 -and $script:PathKeysClosed -eq 3) 'An existing or variable-based entry was duplicated'
            }
            $script:SavedUserPath = $null; $script:SavedUserPathKind = $null; $script:PathWrites = 0
            Add-NativeUserPath 'C:\first'
            Assert-True ($script:SavedUserPath -ceq 'C:\first' -and
                $script:SavedUserPathKind -eq [Microsoft.Win32.RegistryValueKind]::ExpandString) 'A fresh account did not get an expandable PATH'
            $script:SavedUserPath = @('C:\multi'); $script:SavedUserPathKind = [Microsoft.Win32.RegistryValueKind]::MultiString
            Assert-Throws { Add-NativeUserPath 'C:\second' } 'not text'
            Assert-True ($script:PathWrites -eq 1) 'An unexpected PATH type was overwritten'
        } finally { $env:PATH = $savedPath }
    }

    & {
        function Get-NativeCommand { if ($script:GitAvailable) { return 'Mock-NativeGit' } }
        function Mock-NativeGit {
            if ($args -contains '--get') {
                $global:LASTEXITCODE = $script:GitQueryExit
                if ($script:GitQueryExit -eq 0) { return $script:GitSetting }
            } else {
                $script:GitWrites++
                Assert-True (($args -join ' ') -eq 'config --global core.longpaths true') 'Git setting changed outside the intended user scope'
                $global:LASTEXITCODE = $script:GitWriteExit
            }
        }
        $script:GitAvailable = $false
        Ensure-NativeGitSettings -Plan
        Assert-Throws { Ensure-NativeGitSettings } 'Git is unavailable'
        $script:GitAvailable = $true
        $script:GitQueryExit = 1; $script:GitWriteExit = 0; $script:GitWrites = 0
        Ensure-NativeGitSettings -Plan
        Assert-True ($script:GitWrites -eq 0) 'Git configuration changed during a plan'
        Ensure-NativeGitSettings
        Assert-True ($script:GitWrites -eq 1) 'Unset Git long-path support was not enabled'
        foreach ($value in @('true', 'false')) {
            $script:GitQueryExit = 0; $script:GitSetting = $value
            Ensure-NativeGitSettings
        }
        Assert-True ($script:GitWrites -eq 1) 'An explicit Git setting was overwritten'
        $script:GitQueryExit = 128
        Assert-Throws { Ensure-NativeGitSettings } 'Could not read Git'
        $script:GitQueryExit = 1; $script:GitWriteExit = 5
        Assert-Throws { Ensure-NativeGitSettings } 'Could not enable Git'
    }

    # A visible WinGet alias may still fail on a fresh account.
    & {
        function Get-Command {
            if ($script:WingetVisible) { [pscustomobject]@{ Source = 'Invoke-WingetVersionFixture' } }
        }
        function Invoke-WingetVersionFixture {
            Assert-True ($args[0] -eq '--version') 'WinGet discovery ran a mutating command'
            $global:LASTEXITCODE = $script:WingetVersionExit
            if ($global:LASTEXITCODE -eq 0) { 'v1.12.0' }
        }
        function Add-AppxPackage {
            $script:WingetRegistrations++
            if ($script:WingetRegistrationWorks) {
                $script:WingetVisible = $true
                $script:WingetVersionExit = 0
            }
        }
        function Install-PackageProvider {
            param($Name, $Scope, [switch]$Force)
            Assert-True ($Name -eq 'NuGet' -and $Scope -eq 'CurrentUser') 'NuGet bootstrap requires machine-wide rights'
        }
        function Install-Module {
            param($Name, $Scope, [switch]$Force, $Repository)
            Assert-True ($Name -eq 'Microsoft.WinGet.Client' -and $Scope -eq 'CurrentUser') 'WinGet module requires machine-wide rights'
        }
        function Import-Module { }
        function Repair-WinGetPackageManager {
            $script:WingetRepairs++
            if ($script:WingetRepairWorks) { $script:WingetVersionExit = 0 }
        }
        $script:WingetRegistrations = 0
        $script:WingetRepairs = 0
        $script:WingetVisible = $true
        $script:WingetVersionExit = 0
        Ensure-Winget
        Assert-True ($script:WingetRegistrations -eq 0 -and $script:WingetRepairs -eq 0) 'A usable WinGet needed no repair'

        $script:WingetVisible = $false
        $script:WingetRegistrationWorks = $true
        Ensure-Winget
        Assert-True ($script:WingetRegistrations -eq 1 -and $script:WingetRepairs -eq 0) 'App Installer registration should suffice when WinGet works afterward'

        $script:WingetVersionExit = 1
        $script:WingetRegistrationWorks = $false
        $script:WingetRepairWorks = $true
        Ensure-Winget
        Assert-True ($script:WingetRegistrations -eq 2 -and $script:WingetRepairs -eq 1) 'The broken WinGet alias bypassed repair'

        $script:WingetVersionExit = 1
        $script:WingetRepairWorks = $false
        Assert-Throws { Ensure-Winget } 'check winget --version in a fresh PowerShell window'
    }

    & {
        $directory = Join-Path $env:LOCALAPPDATA 'Microsoft\WindowsApps'
        $alias = Join-Path $directory 'winget.exe'
        New-Item -ItemType Directory -Path $directory -Force | Out-Null
        Set-Content -LiteralPath $alias -Value 'fixture'
        $originalPath = $env:PATH
        try {
            $env:PATH = 'C:\transient-provider'
            function Test-Winget([string]$Path) {
                return $aliasWorks -and ($Path -eq $alias -or (-not $Path -and $directory -in ($env:PATH -split ';')))
            }
            function Add-AppxPackage { throw 'Registered alias should avoid registration' }
            function Install-PackageProvider { throw 'Registered alias should avoid repair' }
            $aliasWorks = $false
            Assert-True (-not (Use-WingetAppInstallerAlias)) 'A broken alias was marked ready'
            Assert-True ($env:PATH -eq 'C:\transient-provider') 'A broken alias changed PATH'
            $aliasWorks = $true
            Ensure-Winget
            Assert-True ($env:PATH -eq "C:\transient-provider;$directory") 'WinGet discovery did not restore the account alias and keep existing path priority'
            Ensure-Winget
            Assert-True ($env:PATH -eq "C:\transient-provider;$directory") 'WinGet discovery duplicated the alias directory'
        } finally {
            $env:PATH = $originalPath
            Remove-Item -LiteralPath $alias -Force
        }
    }

    # WinGet must verify its already-installed exit and propagate other failures.
    function global:winget.exe {
        $script:WingetCalls += ,$args
        $global:LASTEXITCODE = if ($args[0] -eq 'list') {
            if ($null -ne $script:ListExits -and $script:ListExits.Count) { $script:ListExits.Dequeue() }
            else { $script:ListExit }
        } else { $script:InstallExit }
    }
    try {
        $script:WingetCalls = @(); $script:ListExit = 0; $script:InstallExit = 1602
        $script:ListExits = New-Object 'Collections.Generic.Queue[int]'
        Ensure-WingetPackage T3Tools.T3Code 'T3 install'
        Assert-True ($script:WingetCalls.Count -eq 1 -and $script:WingetCalls[0][0] -eq 'list') 'Installed package triggered a new upgrade'
        foreach ($script:InstallExit in @(0x8A15002B, 0x8A150061)) {
            $script:WingetCalls = @()
            $script:ListExits.Enqueue(1)
            $script:ListExits.Enqueue(0)
            Ensure-WingetPackage T3Tools.T3Code 'T3 install'
            Assert-True ($script:WingetCalls.Count -eq 3 -and $script:WingetCalls[-1][0] -eq 'list') 'Already-installed exit was not verified'
            Assert-True ($script:WingetCalls[1] -contains '--no-upgrade') 'Exact install could retry an already attempted upgrade'
        }
        $script:ListExit = 1
        $script:InstallExit = 0x8A150061
        Assert-Throws { Ensure-WingetPackage T3Tools.T3Code 'T3 install' } 'failed'
        $script:InstallExit = 3010
        Assert-Throws { Ensure-WingetPackage Git.Git 'Git install' } 'restart'
        $rebootFailure = $null
        try { Ensure-WingetPackage Git.Git 'Git install' } catch { $rebootFailure = $_ }
        Assert-True ([bool]$rebootFailure.Exception.Data['Basaltwater.WindowsRestartRequired']) 'Installer restart lost its structured recovery signal'
        Assert-True ($rebootFailure.Exception.Data['Basaltwater.WindowsRestartReason'] -eq 'Git.Git (installer exit code 3010)') 'Installer restart lost its package/exit-code evidence'
        $script:InstallExit = -1978334966
        Assert-Throws { Ensure-WingetPackage Git.Git 'Git install' } 'restart'
        $script:InstallExit = 17
        Assert-Throws { Ensure-WingetPackage Git.Git 'Git install' } 'exit code 17'
        $script:InstallExit = 0
        $override = '--wait --installPath "F:\tools with spaces"'
        Ensure-WingetPackage Microsoft.VisualStudio.2022.BuildTools 'Compiler install' -Override $override
        $forwarded = $script:WingetCalls[-1]
        Assert-True ($forwarded[-2] -eq '--override' -and $forwarded[-1] -eq (ConvertTo-WingetOverride $override)) 'Vendor overrides were split or dropped'
        Ensure-WingetPackage Microsoft.PowerShell 'PowerShell 7 installation' -AllowUpgrade
        Assert-True ($script:WingetCalls[-1] -notcontains '--no-upgrade') 'PowerShell bootstrap could not upgrade an unusable version'
        $script:WingetCalls = @()
        foreach ($exitCode in @(0, -1978335212, -1978335189)) {
            $script:InstallExit = $exitCode
            Update-WingetPackages
        }
        Assert-True ($script:WingetCalls.Count -eq 3) 'Bulk upgrades queried individual packages on a no-op'
        Assert-True (($script:WingetCalls[-1] -join ' ') -eq 'upgrade --all --disable-interactivity --silent --accept-source-agreements --accept-package-agreements') 'Bulk upgrade used unexpected options'
        $script:InstallExit = -1978335188
        $warning = Update-WingetPackages 3>&1
        Assert-True ($warning -is [System.Management.Automation.WarningRecord] -and
            $warning.Message -match 'completed with failures \(exit code -1978335188\).*per-package output.*1602.*UAC') 'Partial WinGet upgrade lost its cancellation guidance'
        Assert-Throws { Ensure-WingetPackage Git.Git 'Git install' } 'exit code -1978335188'
        foreach ($script:InstallExit in @(1602, 0x8A15010C)) {
            $warning = Update-WingetPackages 3>&1
            Assert-True ($warning.Message -match 'upgrade was cancelled.*continue.*UAC') 'Cancelled bulk update stopped setup or lost its warning'
            Assert-Throws { Ensure-WingetPackage Git.Git 'Git install' } 'was cancelled.*UAC'
        }
        $script:InstallExit = 17
        Assert-Throws { Update-WingetPackages } 'exit code 17'
        $script:InstallExit = 3010
        $rebootFailure = $null
        try { Update-WingetPackages } catch { $rebootFailure = $_ }
        Assert-True ([bool]$rebootFailure.Exception.Data['Basaltwater.WindowsRestartRequired']) 'Bulk upgrade lost its restart signal'
        # Name selected packages the bulk upgrade left behind, using one listing per run.
        function global:winget.exe {
            $script:WingetCalls += ,$args
            $global:LASTEXITCODE = if ($args[0] -eq 'install') { $script:InstallExit } else { 0 }
            if ($args[0] -eq 'upgrade' -and $args -notcontains '--all') {
                'Name       Id                      Version Available'
                '-----------------------------------------------------'
                'Vulkan SDK KhronosGroup.VulkanSDK  1.0     2.0'
                'Other      Git.Git.Preview         1.0     2.0'
            }
        }
        $script:WingetCalls = @()
        Update-WingetPackages
        $output = (& {
            Ensure-WingetPackage KhronosGroup.VulkanSDK 'SDK install'
            Ensure-WingetPackage Git.Git 'Git install'
        } 6>&1) -join ' '
        Assert-True ($output -match 'lists a newer KhronosGroup\.VulkanSDK but did not install it.*winget upgrade --id KhronosGroup\.VulkanSDK --exact' -and
            [regex]::Matches($output, 'lists a newer').Count -eq 1) "Skipped update was not reported once: $output"
        Assert-True ((($script:WingetCalls | ForEach-Object { $_[0] }) -join ',') -eq 'upgrade,list,upgrade,list') 'Skipped updates were listed more than once'
        Update-WingetPackages
        $null = Ensure-WingetPackage Git.Git 'Git install' 6>&1
        Assert-True ($script:WingetCalls.Count -eq 7) 'A later bulk upgrade reused the old listing'
        # Side-by-side packages install the skipped release directly.
        $script:InstallExit = 0; $script:WingetCalls = @()
        $output = (Ensure-WingetPackage KhronosGroup.VulkanSDK 'SDK install' -SideBySide 6>&1) -join ' '
        Assert-True (($script:WingetCalls[-1] -join ' ') -eq ('install --id KhronosGroup.VulkanSDK --exact --source winget --silent ' +
            '--disable-interactivity --accept-source-agreements --accept-package-agreements --force') -and
            $output -match 'previous release stays installed' -and $output -notmatch 'WARNING') "Skipped side-by-side release was not installed: $output"
        $script:WingetCalls = @()
        $null = Ensure-WingetPackage Git.Git 'Git install' -SideBySide 6>&1
        Assert-True ((($script:WingetCalls | ForEach-Object { $_[0] }) -join ',') -eq 'list,upgrade') 'A current side-by-side package was reinstalled, or the listing was not refreshed after an install'
        foreach ($case in @(@(1602, 'was cancelled.*UAC'), @(17, 'exit code 17'))) {
            $script:InstallExit = $case[0]
            $output = (Ensure-WingetPackage KhronosGroup.VulkanSDK 'SDK install' -SideBySide 6>&1) -join ' '
            Assert-True ($output -match "WARNING.*$($case[1]).*continues with the installed release") "Failed side-by-side update was not reported: $output"
        }
        $script:InstallExit = 3010
        Assert-Throws { Ensure-WingetPackage KhronosGroup.VulkanSDK 'SDK install' -SideBySide } 'restart'
        $script:WingetUpgradeRan = $false; $script:WingetCalls = @()
        $null = Ensure-WingetPackage KhronosGroup.VulkanSDK 'SDK install' -SideBySide 6>&1
        Assert-True ($script:WingetCalls.Count -eq 1) 'Setup updated the SDK although package upgrades were skipped'
    } finally { Remove-Item Function:\winget.exe; $script:WingetUpgradeRan = $false; $script:WingetRemaining = $null }

    # Source staging and resume use the saved native selection, never WSL.
    function global:Get-CimInstance { return [pscustomobject]@{ ProductType = 1; BuildNumber = 26100 } }
    function global:Get-PSDrive { return [pscustomobject]@{ Free = 100GB } }
    function global:Get-Volume {
        param($DriveLetter)
        if ($DriveLetter -ne 'X') { return @{ FileSystem = 'NTFS'; HealthStatus = 'Healthy' } }
    }
    function global:Join-Path {
        param([string]$Path, [string]$ChildPath)
        # The mocked F: volume need not exist on this PC. Join-Path otherwise
        # consults the real provider before storage validation can use the mock.
        if ($Path -match '\AF:[\\/]') { return [IO.Path]::Combine($Path, $ChildPath) }
        Microsoft.PowerShell.Management\Join-Path -Path $Path -ChildPath $ChildPath
    }
    function global:Invoke-RestMethod {
        param($Uri)
        $global:AgentInstallerTestRequests += $Uri
        return @{ sha = $global:AgentInstallerTestRevision }
    }
    function global:Invoke-WebRequest {
        param([switch]$UseBasicParsing, [string]$Uri, [string]$OutFile)
        Assert-True ($ProgressPreference -eq 'SilentlyContinue') 'Source download can render slow Windows PowerShell progress'
        if ($Uri -notmatch '/archive/([a-f0-9]{40})\.zip\z' -or
            -not $global:AgentInstallerTestArchives.ContainsKey($Matches[1])) { throw 'Unexpected source download' }
        Copy-Item -LiteralPath $global:AgentInstallerTestArchives[$Matches[1]] -Destination $OutFile
    }
    function global:wsl.exe { throw 'Native installer invoked WSL' }
    function global:Read-Host { throw 'Native installer prompted for a Linux account' }
    $global:AgentInstallerTestRevision = 'a' * 40
    $global:AgentInstallerTestArchives = @{}
    $global:AgentInstallerTestCalls = @()
    $global:AgentInstallerTestRequests = @()
    $global:AgentInstallerTestFailure = $true
    $global:AgentInstallerTestCompletions = @()
    $global:AgentInstallerTestRetentions = @()
    $global:AgentInstallerTestEntryRoots = @()
    $global:AgentInstallerTestRebootRequired = $false
    $global:AgentInstallerTestRestartCalls = @()
    $global:AgentInstallerTestNeedsShell = $false
    $global:AgentInstallerTestShellOptions = $null
    try {
        Assert-Throws { & (Join-Path $repo 'install.ps1') -Profile agent_windows -Plan } 'requires -AgentTool'
        $wslPlan = & (Join-Path $repo 'install.ps1') -Profile server_wsl -Plan 6>&1 | Out-String
        Assert-True ($wslPlan -match '01\. Updating installed Windows packages \(winget upgrade --all\)') 'WSL plan omitted Windows package upgrades'
        Assert-Throws { & (Join-Path $repo 'install.ps1') -Profile server_wsl -Resume -Plan } 'No saved server_wsl setup is available to resume'
        $splitPlan = & (Join-Path $repo 'install.ps1') -Profile agent_windows -AgentTool codex -StorageDrive f: -Plan 6>&1 | Out-String
        Assert-True ($splitPlan -match '02\. Updating installed Windows packages \(winget upgrade --all\)') 'Native plan omitted Windows package upgrades after storage preparation'
        Assert-True ($splitPlan -match 'F:\\Basaltwater\\cache\\npm') 'Checkout setup did not resolve the drive-based layout'
        Assert-Throws { & (Join-Path $repo 'install.ps1') -Profile agent_windows -StorageDrive F -StorageRoot 'F:\custom' -Plan } 'Choose StorageDrive or StorageRoot'
        foreach ($revision in @(('a' * 40), ('b' * 40), ('c' * 40), ('d' * 40))) {
            $pinned = Join-Path $temporary "archive-source\basaltwater-$revision"
            New-Item -ItemType Directory -Path (Join-Path $pinned 'windows') -Force | Out-Null
            Copy-Item -LiteralPath (Join-Path $repo 'install.ps1') -Destination (Join-Path $pinned 'install.ps1')
            $entry = Join-Path $pinned 'install.ps1'
            (Get-Content -LiteralPath $entry -Raw).Replace('$ErrorActionPreference = "Stop"',
                '$ErrorActionPreference = "Stop"; $global:AgentInstallerTestEntryRoots += $PSScriptRoot') |
                Set-Content -LiteralPath $entry -Encoding UTF8
            if ($revision -eq ('c' * 40)) {
                Set-Content -LiteralPath (Join-Path $pinned 'install.ps1') -Value @'
[CmdletBinding()]
param([string]$Profile, [switch]$Resume)
throw 'Older pinned installer must not execute with unsupported selections'
'@
            }
            if ($revision -eq ('d' * 40)) {
                $entry = Join-Path $pinned 'install.ps1'
                (Get-Content -LiteralPath $entry -Raw).Replace('$ErrorActionPreference = "Stop"',
                    "throw 'simulated source entry failure'") | Set-Content -LiteralPath $entry -Encoding UTF8
            }
            Set-Content -LiteralPath (Join-Path $pinned 'windows\Bootstrap.Common.ps1') -Value 'function Ensure-Winget { }'
            Set-Content -LiteralPath (Join-Path $pinned 'windows\Development.Common.ps1') -Value 'function Assert-NativeDevelopmentIdle { }'
            Set-Content -LiteralPath (Join-Path $pinned 'windows\PowerShell.Common.ps1') -Value @'
function Test-NativePowerShell7Host { return (-not $global:AgentInstallerTestNeedsShell) }
function Ensure-NativePowerShell7 { return 'C:\verified\pwsh.exe' }
function Invoke-NativePowerShell7Installer($Shell, $Installer, $Options) {
    $global:AgentInstallerTestShellOptions = $Options
    $global:AgentInstallerTestNeedsShell = $false
    & $Installer @Options
}
'@
            Set-Content -LiteralPath (Join-Path $pinned 'windows\T3Completion.Common.ps1') -Value @'
function Invoke-NativeSetupCompletion {
    param($Source, [switch]$T3CodeDesktop, [switch]$NoRestartT3, $SetupState, [switch]$NoReboot)
    $receipt = Get-Content -LiteralPath (Join-Path $env:LOCALAPPDATA 'Basaltwater\windows-setup.json') -Raw | ConvertFrom-Json
    if ($receipt.Phase -ne 'complete') { throw 'Desktop completion preceded successful setup receipt' }
    $global:AgentInstallerTestCompletions += [pscustomobject]@{ Source = $Source; Desktop = [bool]$T3CodeDesktop;
        NoRestartT3 = [bool]$NoRestartT3; NoReboot = [bool]$NoReboot }
}
'@
            Set-Content -LiteralPath (Join-Path $pinned 'windows\WindowsRestart.Common.ps1') -Value @'
function Clear-NativeWindowsRestart { }
function Invoke-NativeWindowsRestart {
    param($State, [switch]$Required, [switch]$NoReboot, [switch]$NoRestartT3, $InstallerReason, [switch]$SkipWingetUpgrade)
    $global:AgentInstallerTestRestartCalls += [pscustomobject]@{ Phase = $State.Phase; Required = [bool]$Required;
        NoReboot = [bool]$NoReboot; InstallerReason = $InstallerReason; SkipWingetUpgrade = [bool]$SkipWingetUpgrade }
    return (-not $NoReboot)
}
'@
            Set-Content -LiteralPath (Join-Path $pinned 'windows\SourceRetention.Common.ps1') -Value @'
function Invoke-NativeSourceRetention($StateDirectory) {
    $held = $false
    try { [IO.File]::Open((Join-Path $StateDirectory 'setup.lock'), 'Open', 'ReadWrite', 'None').Dispose() }
    catch [IO.IOException] { $held = $true }
    $receipt = Get-Content -LiteralPath (Join-Path $StateDirectory 'windows-setup.json') -Raw | ConvertFrom-Json
    $global:AgentInstallerTestRetentions += [pscustomobject]@{ Locked = $held; Phase = $receipt.Phase
        Completions = $global:AgentInstallerTestCompletions.Count }
}
'@
            Copy-Item -LiteralPath (Join-Path $repo 'windows\DevelopmentStorage.Common.ps1') -Destination (Join-Path $pinned 'windows\DevelopmentStorage.Common.ps1')
            Set-Content -LiteralPath (Join-Path $pinned 'windows\AgentWorkstation.Common.ps1') -Value @'
function Invoke-NativeAgentSetup {
    param($Source, $AgentTool, [switch]$Node, [switch]$Python, [switch]$Go, [switch]$NodeVersions,
          [switch]$GameDev, [switch]$ShaderTools, [switch]$Godot, [switch]$Sunshine, $StorageRoot, [switch]$T3CodeDesktop,
          [switch]$Plan, [switch]$SkipWingetUpgrade)
    $global:AgentInstallerTestCalls += [pscustomobject]@{ Source = $Source; Tools = $AgentTool; Node = [bool]$Node;
        Python = [bool]$Python; Go = [bool]$Go; NodeVersions = [bool]$NodeVersions;
        GameDev = [bool]$GameDev; ShaderTools = [bool]$ShaderTools; Godot = [bool]$Godot; Sunshine = [bool]$Sunshine; StorageRoot = $StorageRoot;
        Desktop = [bool]$T3CodeDesktop; Plan = [bool]$Plan; SkipWingetUpgrade = [bool]$SkipWingetUpgrade }
    if ($global:AgentInstallerTestFailure) { throw 'simulated interrupted native setup' }
    if ($global:AgentInstallerTestRebootRequired) {
        $failure = New-Object InvalidOperationException('simulated package restart required')
        $failure.Data['Basaltwater.WindowsRestartRequired'] = $true
        $failure.Data['Basaltwater.WindowsRestartReason'] = 'fixture package (installer exit code 3010)'
        throw $failure
    }
}
'@
            $archive = Join-Path $temporary ($revision + '.zip')
            Compress-Archive -LiteralPath $pinned -DestinationPath $archive
            $zip = [IO.Compression.ZipFile]::Open($archive, [IO.Compression.ZipArchiveMode]::Update)
            try { $zip.CreateEntry("basaltwater-$revision/" + ('long-path/' * 40) + 'proof.txt') | Out-Null }
            finally { $zip.Dispose() }
            $global:AgentInstallerTestArchives[$revision] = $archive
        }
        $lockDirectory = Join-Path $env:LOCALAPPDATA 'Basaltwater'
        New-Item -ItemType Directory -Path $lockDirectory -Force | Out-Null
        $held = [IO.File]::Open((Join-Path $lockDirectory 'setup.lock'), [IO.FileMode]::OpenOrCreate,
            [IO.FileAccess]::ReadWrite, [IO.FileShare]::None)
        try {
            foreach ($profile in @('agent_windows', 'server_wsl')) {
                Assert-Throws { & (Join-Path $repo 'install.ps1') -Profile $profile -AgentTool codex } 'Another Windows setup'
            }
            Assert-True ($global:AgentInstallerTestRequests.Count -eq 0) 'Locked fresh setup resolved source before taking the lock'
            Assert-True (-not (Test-Path -LiteralPath (Join-Path $lockDirectory 'windows-setup.json'))) 'Locked fresh setup wrote state'
        } finally { $held.Dispose() }
        Assert-Throws { & (Join-Path $repo 'install.ps1') -Profile agent_windows -AgentTool codex -Channel dev -Node -Python -GameDev -ShaderTools -Godot -Sunshine -StorageRoot 'F:\coding with spaces' } 'interrupted native setup'
        Assert-True ($global:AgentInstallerTestRequests[-1] -match '/commits/main$') 'Dev channel did not resolve main'
        $nativeStatePath = Join-Path $env:LOCALAPPDATA 'Basaltwater\windows-setup.json'
        $nativeState = Get-Content -LiteralPath $nativeStatePath -Raw | ConvertFrom-Json
        Assert-True ($nativeState.Phase -eq 'applying') 'Failed native setup was marked complete'
        Assert-True ($global:AgentInstallerTestCompletions.Count -eq 0) 'Failed setup queued desktop completion'
        Assert-True ($nativeState.Source -eq (Join-Path $env:LOCALAPPDATA "Basaltwater\source\$($nativeState.Revision)")) 'Downloaded source was not staged at the pinned revision'
        Assert-True ([IO.File]::Exists('\\?\' + $nativeState.Source + '\' + ('long-path\' * 40) + 'proof.txt')) 'Long source archive path was not extracted and moved'
        Assert-True (-not (Test-Path -LiteralPath (Join-Path $env:LOCALAPPDATA 'Basaltwater\wsl-setup.json'))) 'Native installer wrote WSL state'
        $global:AgentInstallerTestFailure = $false
        $beforePlan = (Get-FileHash -LiteralPath $nativeStatePath -Algorithm SHA256).Hash
        $beforePlanRequests = $global:AgentInstallerTestRequests.Count
        & (Join-Path $repo 'install.ps1') -Profile agent_windows -Plan
        Assert-True ($global:AgentInstallerTestCalls[-1].Plan -and $global:AgentInstallerTestCalls[-1].Python) 'Resume plan lost saved selections'
        Assert-True ($global:AgentInstallerTestCalls[-1].GameDev -and $global:AgentInstallerTestCalls[-1].ShaderTools) 'Resume plan lost game selections'
        Assert-True $global:AgentInstallerTestCalls[-1].Godot 'Resume plan lost Godot selection'
        Assert-True $global:AgentInstallerTestCalls[-1].Sunshine 'Resume plan lost Sunshine selection'
        Assert-True ((Get-FileHash -LiteralPath $nativeStatePath -Algorithm SHA256).Hash -eq $beforePlan) 'Resume plan rewrote setup state'
        Assert-True ($global:AgentInstallerTestCompletions.Count -eq 0) 'Plan queued desktop completion'
        Assert-True ($global:AgentInstallerTestRetentions.Count -eq 0) 'Failed setup or a plan pruned staged source'
        Assert-True ($global:AgentInstallerTestRequests.Count -eq $beforePlanRequests) 'Default rerun preview downloaded source'
        $beforeRerunEntries = $global:AgentInstallerTestEntryRoots.Count
        & (Join-Path $repo 'install.ps1') -Profile agent_windows
        $nativeState = Get-Content -LiteralPath $nativeStatePath -Raw | ConvertFrom-Json
        Assert-True ($nativeState.Phase -eq 'complete') 'Native resume did not complete'
        Assert-True ($global:AgentInstallerTestCompletions.Count -eq 1 -and $global:AgentInstallerTestCompletions[-1].Desktop) 'Successful setup did not queue selected desktop completion'
        $retention = @($global:AgentInstallerTestRetentions)
        Assert-True ($retention.Count -eq 1 -and $retention[0].Locked -and $retention[0].Phase -eq 'complete' -and
            $retention[0].Completions -eq 0) 'Source pruning ran without the setup lock, before success or after completion was queued'
        Assert-True ($global:AgentInstallerTestRequests.Count -eq $beforePlanRequests + 1) 'Default rerun skipped source resolution or resolved it recursively'
        Assert-True ($global:AgentInstallerTestEntryRoots.Count -eq $beforeRerunEntries + 1 -and
            $global:AgentInstallerTestEntryRoots[-1] -eq $nativeState.Source) 'Unchanged-source rerun did not enter the pinned installer with its companion helpers'
        $global:AgentInstallerTestRebootRequired = $true
        $beforeRestart = $global:AgentInstallerTestCompletions.Count
        & (Join-Path $repo 'install.ps1') -Profile agent_windows
        Assert-True ((Get-Content -LiteralPath $nativeStatePath -Raw | ConvertFrom-Json).Phase -eq 'restart-required' -and
            $global:AgentInstallerTestRestartCalls[-1].Required -and
            $global:AgentInstallerTestCompletions.Count -eq $beforeRestart) 'Package reboot did not preserve interrupted setup before queuing Windows restart'
        Assert-True ($global:AgentInstallerTestRestartCalls[-1].InstallerReason -eq 'fixture package (installer exit code 3010)') 'Installer entrypoint dropped the package restart evidence'
        Assert-Throws { & (Join-Path $repo 'install.ps1') -Profile agent_windows -NoReboot } 'package restart required'
        Assert-True ($global:AgentInstallerTestRestartCalls[-1].NoReboot) 'Package restart ignored the reboot opt-out across source handoff'
        $global:AgentInstallerTestRebootRequired = $false
        & (Join-Path $repo 'install.ps1') -Profile agent_windows -NoReboot
        Assert-True $global:AgentInstallerTestCompletions[-1].NoReboot 'Successful completion lost the reboot opt-out'
        $global:AgentInstallerTestNeedsShell = $true
        & (Join-Path $repo 'install.ps1') -Profile agent_windows -NoReboot -NoRestartT3 -SkipWingetUpgrade
        Assert-True ($global:AgentInstallerTestShellOptions.Resume -and $global:AgentInstallerTestShellOptions.NoUpdateSource -and
            $global:AgentInstallerTestShellOptions.NoReboot -and $global:AgentInstallerTestShellOptions.NoRestartT3 -and
            $global:AgentInstallerTestCalls[-1].SkipWingetUpgrade) 'PowerShell 7 handoff lost saved-source/runtime flags'
        $savedFixtureText = Get-Content -LiteralPath $nativeStatePath -Raw
        Set-Content -LiteralPath (Join-Path $nativeState.Source 'windows\Webhook.Common.ps1') -Value @'
function Read-NativeWebhookTarget($Protected) { }
function Send-NativeSetupWebhook($State, $Outcome) {
    $State | Add-Member NoteProperty WebhookDelivery ([pscustomobject]@{ SetupOutcome = $Outcome; State = 'attempted' }) -Force
}
'@
        try {
            & (Join-Path $repo 'install.ps1') -Profile agent_windows -NoUpdateSource -NotifyWebhook 'https://hooks.example.invalid/setup'
            $result = Get-Content -LiteralPath $nativeStatePath -Raw | ConvertFrom-Json
            Assert-True ($result.Phase -eq 'complete' -and $result.WebhookDelivery.SetupOutcome -eq 'complete') 'Foreground setup lost the successful webhook receipt'
            $global:AgentInstallerTestFailure = $true
            Assert-Throws { & (Join-Path $repo 'install.ps1') -Profile agent_windows -NoUpdateSource } 'interrupted native setup'
            $result = Get-Content -LiteralPath $nativeStatePath -Raw | ConvertFrom-Json
            Assert-True ($result.Phase -eq 'applying' -and $result.WebhookDelivery.SetupOutcome -eq 'failed') 'A failed rerun retained the previous successful webhook receipt'
        } finally {
            $global:AgentInstallerTestFailure = $false
            Set-Content -LiteralPath $nativeStatePath -Value $savedFixtureText -Encoding UTF8
        }
        $held = [IO.File]::Open((Join-Path $lockDirectory 'setup.lock'), [IO.FileMode]::Open,
            [IO.FileAccess]::ReadWrite, [IO.FileShare]::None)
        $beforeLocked = (Get-FileHash -LiteralPath $nativeStatePath).Hash
        try {
            foreach ($profile in @('agent_windows', 'server_wsl')) {
                Assert-Throws { & (Join-Path $repo 'install.ps1') -Profile $profile -Resume } 'Another Windows setup'
            }
            & (Join-Path $repo 'install.ps1') -Profile agent_windows -Resume -Plan
            Assert-True ((Get-FileHash -LiteralPath $nativeStatePath).Hash -eq $beforeLocked) 'Locked resume/plan changed state'
        } finally { $held.Dispose() }
        Assert-True ($global:AgentInstallerTestCalls[-1].Node -and $global:AgentInstallerTestCalls[-1].Python -and
            $global:AgentInstallerTestCalls[-1].Desktop) 'Native resume lost the saved tools/desktop defaults'
        Assert-True ('codex' -in $global:AgentInstallerTestCalls[-1].Tools) 'Selected native provider was not saved'
        $beforeRuntimePlan = (Get-FileHash -LiteralPath $nativeStatePath).Hash
        & (Join-Path $repo 'install.ps1') -Profile agent_windows -Resume -Go -AgentTool claude -Node:$false -Python:$false -T3CodeDesktop:$false -Plan
        $selected = $global:AgentInstallerTestCalls[-1]
        Assert-True ($selected.Go -and -not $selected.Node -and -not $selected.Python -and
            -not $selected.Desktop -and 'claude' -in $selected.Tools -and 'codex' -in $selected.Tools) 'Resume preview ignored explicit runtime/provider/desktop changes'
        Assert-True ((Get-FileHash -LiteralPath $nativeStatePath).Hash -eq $beforeRuntimePlan) 'Runtime/provider preview rewrote saved state'
        & (Join-Path $repo 'install.ps1') -Profile agent_windows -Resume -Go -AgentTool claude -Node:$false -Python:$false -T3CodeDesktop:$false
        $selected = $global:AgentInstallerTestCalls[-1]
        Assert-True ($selected.Go -and -not $selected.Node -and -not $selected.Python -and
            -not $selected.Desktop -and 'claude' -in $selected.Tools) 'Resume application ignored explicit runtime/provider/desktop changes'
        & (Join-Path $repo 'install.ps1') -Profile agent_windows -Resume -Node -Python -T3CodeDesktop
        $selected = $global:AgentInstallerTestCalls[-1]
        Assert-True ($selected.Node -and $selected.Python -and $selected.Desktop -and $selected.Go -and
            'claude' -in $selected.Tools) 'Reselection lost saved runtime/provider settings'
        $global:AgentInstallerTestRevision = 'b' * 40
        $beforeDefaultUpdate = $global:AgentInstallerTestRequests.Count
        $stageOutput = & (Join-Path $repo 'install.ps1') -Profile agent_windows -NoRestartT3 6>&1 | Out-String
        Assert-True ($stageOutput -match 'Resolved [a-f0-9]{40} in ' -and
            $stageOutput -match 'Downloaded source in ' -and $stageOutput -match 'Staged source in ') 'Source update omitted stage timings'
        $nativeState = Get-Content -LiteralPath $nativeStatePath -Raw | ConvertFrom-Json
        Assert-True ($nativeState.Revision -eq $global:AgentInstallerTestRevision -and
            $global:AgentInstallerTestCalls[-1].Source -eq $nativeState.Source) 'Source update did not execute the newly pinned source'
        Assert-True ($global:AgentInstallerTestRequests.Count -eq $beforeDefaultUpdate + 1 -and
            $global:AgentInstallerTestCompletions[-1].NoRestartT3) 'Default source transition repeated downloads or lost the restart opt-out'
        Assert-True ($global:AgentInstallerTestCalls[-1].Go -and 'claude' -in $global:AgentInstallerTestCalls[-1].Tools) 'Source update lost saved runtime/provider additions'
        Assert-True ($global:AgentInstallerTestCalls[-1].GameDev -and $global:AgentInstallerTestCalls[-1].ShaderTools) 'Source update lost game selections'
        Assert-True $global:AgentInstallerTestCalls[-1].Godot 'Source update lost Godot selection'
        Assert-True $global:AgentInstallerTestCalls[-1].Sunshine 'Source update lost Sunshine selection'
        Assert-True ($global:AgentInstallerTestCalls[-1].StorageRoot -eq 'F:\coding with spaces') 'Source update lost external storage'
        $global:AgentInstallerTestRevision = 'a' * 40
        $beforePinnedApply = $global:AgentInstallerTestRequests.Count
        $beforePinnedEntries = $global:AgentInstallerTestEntryRoots.Count
        & (Join-Path $repo 'install.ps1') -Profile agent_windows -NoUpdateSource
        Assert-True ($global:AgentInstallerTestRequests.Count -eq $beforePinnedApply -and
            (Get-Content -LiteralPath $nativeStatePath -Raw | ConvertFrom-Json).Revision -eq ('b' * 40)) 'Source opt-out resolved or replaced the saved revision'
        Assert-True ($global:AgentInstallerTestEntryRoots.Count -eq $beforePinnedEntries + 1 -and
            $global:AgentInstallerTestEntryRoots[-1] -eq $nativeState.Source) 'Source opt-out bypassed the pinned installer entry'
        Assert-True (-not $global:AgentInstallerTestCompletions[-1].NoRestartT3) 'Restart opt-out was persisted across invocations'
        Assert-True (-not $global:AgentInstallerTestCompletions[-1].NoReboot) 'Windows reboot opt-out was persisted across invocations'
        Assert-True (-not $global:AgentInstallerTestCalls[-1].SkipWingetUpgrade) 'WinGet upgrade opt-out was persisted across invocations'
        Assert-Throws { & (Join-Path $repo 'install.ps1') -Profile agent_windows -UpdateSource -NoUpdateSource -Plan } 'Choose UpdateSource or NoUpdateSource'
        Assert-Throws { & (Join-Path $repo 'install.ps1') -Profile agent_windows -Version main -NoUpdateSource -Plan } 'Version cannot be combined'
        $global:AgentInstallerTestRevision = 'd' * 40
        Assert-Throws { & (Join-Path $repo 'install.ps1') -Profile agent_windows -Resume -UpdateSource -Channel dev } 'source entry failure'
        $failedUpdate = Get-Content -LiteralPath $nativeStatePath -Raw | ConvertFrom-Json
        Assert-True ($failedUpdate.Phase -eq 'staged' -and $failedUpdate.Revision -eq ('d' * 40)) 'Failed source entry was marked complete'
        Assert-True ($global:AgentInstallerTestRequests[-1] -match '/commits/main$') 'Dev source update did not resolve main'
        $global:AgentInstallerTestRevision = 'b' * 40
        & (Join-Path $repo 'install.ps1') -Profile agent_windows -Resume -UpdateSource
        Assert-True ((Get-Content -LiteralPath $nativeStatePath -Raw | ConvertFrom-Json).Phase -eq 'complete') 'Source recovery did not complete'
        & (Join-Path $repo 'install.ps1') -Profile agent_windows -Resume -StorageDrive 'f:' -Plan
        Assert-True ($global:AgentInstallerTestCalls[-1].StorageRoot -eq 'F:\Basaltwater') 'Drive preview retained the old custom root'
        & (Join-Path $repo 'install.ps1') -Profile agent_windows -Resume -StorageDrive f
        $nativeState = Get-Content -LiteralPath $nativeStatePath -Raw | ConvertFrom-Json
        Assert-True ($nativeState.StorageRoot -eq 'F:\Basaltwater' -and
            -not $nativeState.PSObject.Properties['StorageDrive']) 'Drive selection was not saved as one canonical root'
        & (Join-Path $repo 'install.ps1') -Profile agent_windows -Resume -UpdateSource
        Assert-True ($global:AgentInstallerTestCalls[-1].StorageRoot -eq 'F:\Basaltwater') 'Refresh forgot the split-storage selection'
        $beforeBadStorage = (Get-FileHash -LiteralPath $nativeStatePath).Hash
        $beforeBadCalls = $global:AgentInstallerTestCalls.Count
        foreach ($emptyRoot in @('', ' ')) {
            Assert-Throws { & (Join-Path $repo 'install.ps1') -Profile agent_windows -Resume -StorageRoot $emptyRoot } 'StorageRoot cannot be empty'
            Assert-Throws { & (Join-Path $repo 'install.ps1') -Profile agent_windows -Resume -UpdateSource -StorageRoot $emptyRoot -Plan } 'StorageRoot cannot be empty'
        }
        Assert-Throws { & (Join-Path $repo 'install.ps1') -Profile agent_windows -Resume -StorageDrive X } 'healthy mounted NTFS'
        Assert-Throws { & (Join-Path $repo 'install.ps1') -Profile agent_windows -Resume -UpdateSource -StorageDrive X } 'healthy mounted NTFS'
        $linkedRoot = Join-Path $temporary 'unsafe storage'
        New-Item -ItemType Directory -Path (Join-Path $linkedRoot 'cache') -Force | Out-Null
        $linkedCache = Join-Path $linkedRoot 'cache\npm'
        New-Item -ItemType Junction -Path $linkedCache -Target $temporary | Out-Null
        try {
            Assert-Throws { & (Join-Path $repo 'install.ps1') -Profile agent_windows -Resume -StorageRoot $linkedRoot } 'junctions/symlinks'
        } finally { [IO.Directory]::Delete($linkedCache) }
        Assert-True ((Get-FileHash -LiteralPath $nativeStatePath).Hash -eq $beforeBadStorage -and
            $global:AgentInstallerTestCalls.Count -eq $beforeBadCalls) 'Invalid storage changed saved state or entered setup'
        Assert-Throws { & (Join-Path $repo 'install.ps1') -Profile agent_windows -StorageDrive F -StorageRoot 'F:\other' -Plan } 'Choose StorageDrive or StorageRoot'
        Assert-Throws { & (Join-Path $repo 'install.ps1') -Profile agent_windows -StorageDrive 'F:\folder' -Plan } 'StorageDrive'
        $savedFreshLocal = $env:LOCALAPPDATA
        try {
            $env:LOCALAPPDATA = Join-Path $temporary 'fresh split account'
            Assert-Throws { & (Join-Path $repo 'install.ps1') -Profile agent_windows -AgentTool codex -StorageDrive X } 'healthy mounted NTFS'
            Assert-True (-not (Test-Path -LiteralPath (Join-Path $env:LOCALAPPDATA 'Basaltwater\windows-setup.json'))) 'Fresh invalid storage created saved selections'
            $beforeFreshRequests = $global:AgentInstallerTestRequests.Count
            & (Join-Path $repo 'install.ps1') -Profile agent_windows -AgentTool codex -StorageDrive F: -Channel dev -Version release-test -NoRestartT3
            Assert-True ($global:AgentInstallerTestRequests[-1] -match '/commits/release-test$') 'Version did not override the channel'
            $freshState = Get-Content -LiteralPath (Join-Path $env:LOCALAPPDATA 'Basaltwater\windows-setup.json') -Raw | ConvertFrom-Json
            Assert-True ($freshState.Phase -eq 'complete' -and $freshState.StorageRoot -eq 'F:\Basaltwater') 'Fresh drive-based setup did not complete with saved storage'
            Assert-True ($global:AgentInstallerTestRequests.Count -eq $beforeFreshRequests + 1 -and
                $global:AgentInstallerTestCompletions[-1].NoRestartT3) 'Fresh source staging fetched twice or lost the restart opt-out'
        } finally { $env:LOCALAPPDATA = $savedFreshLocal }
        # Old saved states acquire false defaults; new opt-ins can be saved on resume.
        $nativeState.PSObject.Properties.Remove('NodeVersions')
        $nativeState.PSObject.Properties.Remove('GameDev')
        $nativeState.PSObject.Properties.Remove('ShaderTools')
        $nativeState.PSObject.Properties.Remove('Godot')
        $nativeState.PSObject.Properties.Remove('Sunshine')
        $nativeState.PSObject.Properties.Remove('StorageRoot')
        $nativeState | ConvertTo-Json -Depth 6 | Set-Content -LiteralPath $nativeStatePath -Encoding UTF8
        & (Join-Path $repo 'install.ps1') -Profile agent_windows -Resume -NodeVersions
        Assert-True ($global:AgentInstallerTestCalls[-1].NodeVersions -and
            -not $global:AgentInstallerTestCalls[-1].GameDev -and -not $global:AgentInstallerTestCalls[-1].Godot) 'Legacy state defaults/resume opt-in were not respected'
        & (Join-Path $repo 'install.ps1') -Profile agent_windows -Resume -Godot
        Assert-True $global:AgentInstallerTestCalls[-1].Godot 'Existing Windows setup could not adopt Godot'
        Assert-True (-not $global:AgentInstallerTestCalls[-1].Sunshine) 'Legacy state unexpectedly selected Sunshine'
        $beforeSunshinePlan = (Get-FileHash -LiteralPath $nativeStatePath).Hash
        & (Join-Path $repo 'install.ps1') -Profile agent_windows -Resume -Sunshine -Plan
        Assert-True ($global:AgentInstallerTestCalls[-1].Sunshine -and
            (Get-FileHash -LiteralPath $nativeStatePath).Hash -eq $beforeSunshinePlan) 'Sunshine preview changed saved selections'
        & (Join-Path $repo 'install.ps1') -Profile agent_windows -Resume -Sunshine
        Assert-True $global:AgentInstallerTestCalls[-1].Sunshine 'Existing setup could not select Sunshine'
        $beforeSunshinePlan = (Get-FileHash -LiteralPath $nativeStatePath).Hash
        & (Join-Path $repo 'install.ps1') -Profile agent_windows -Resume -Sunshine:$false -Plan
        Assert-True (-not $global:AgentInstallerTestCalls[-1].Sunshine -and
            (Get-FileHash -LiteralPath $nativeStatePath).Hash -eq $beforeSunshinePlan) 'Explicit Sunshine opt-out preview was lost or rewrote saved setup'
        $beforeOldSource = (Get-FileHash -LiteralPath $nativeStatePath).Hash
        $global:AgentInstallerTestRevision = 'c' * 40
        Assert-Throws { & (Join-Path $repo 'install.ps1') -Profile agent_windows -Resume -UpdateSource -GameDev } 'Selected source does not support'
        Assert-True ((Get-FileHash -LiteralPath $nativeStatePath).Hash -eq $beforeOldSource) 'Unsupported source update replaced saved selections/revision'
        $savedInstallerLocal = $env:LOCALAPPDATA
        try {
            $env:LOCALAPPDATA = Join-Path $temporary 'fresh old source account'
            Assert-Throws { & (Join-Path $repo 'install.ps1') -Profile agent_windows -AgentTool codex -GameDev } 'Selected source does not support'
            Assert-True (-not (Test-Path -LiteralPath (Join-Path $env:LOCALAPPDATA 'Basaltwater\windows-setup.json'))) 'Unsupported source was saved as an installation'
        } finally { $env:LOCALAPPDATA = $savedInstallerLocal }
        Assert-Throws { & (Join-Path $repo 'install.ps1') -Profile agent_windows -BuildServer -Plan } 'not available with agent_windows'
        Assert-Throws { & (Join-Path $repo 'install.ps1') -Profile agent_windows -Version "main`n" -Plan } 'Invalid release reference'
        Assert-Throws { & (Join-Path $repo 'install.ps1') -GameDev -Plan } 'requires agent_windows'
        Assert-Throws { & (Join-Path $repo 'install.ps1') -Godot -Plan } 'requires agent_windows'
        Assert-Throws { & (Join-Path $repo 'install.ps1') -Sunshine -Plan } 'requires agent_windows'
        Assert-Throws { & (Join-Path $repo 'install.ps1') -StorageDrive F -Plan } 'requires agent_windows'

        & {
            $source = Join-Path $temporary 'pinned WSL source'
            New-Item -ItemType Directory -Path (Join-Path $source 'windows') -Force | Out-Null
            Copy-Item -LiteralPath (Join-Path $repo 'install.ps1') -Destination $source
            Copy-Item -LiteralPath (Join-Path $repo 'windows\Bootstrap.Common.ps1') -Destination (Join-Path $source 'windows')
            Copy-Item -LiteralPath (Join-Path $repo 'windows\SetupOutput.Common.ps1') -Destination (Join-Path $source 'windows')
            New-Item -ItemType File -Path (Join-Path $source 'windows\wsl_prepare.py') | Out-Null
            $wslStatePath = Join-Path $env:LOCALAPPDATA 'Basaltwater\wsl-setup.json'
            $wslState = @{ Version = 1; Profile = 'server_wsl'; OwnerSid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value;
                Revision = 'e' * 40; Source = $source; Phase = 'complete'; Distro = 'Ubuntu-24.04'; DistroSelection = 'explicit';
                LinuxUser = 'fixture'; BuildServer = $false; T3CodeDesktop = $false;
                Node = $true; Python = $true; Go = $false; AgentTool = @('gh', 'codex') }
            $wslInstaller = Join-Path $source 'install.ps1'
            $previewState = $wslState.Clone()
            $previewState.BuildServer = $true
            $previewState.T3CodeDesktop = $true
            $previewState.GitHubRunner = @{ Repository = @('example/project') }
            $previewState | ConvertTo-Json | Set-Content -LiteralPath $wslStatePath -Encoding UTF8
            $before = (Get-FileHash -LiteralPath $wslStatePath).Hash
            $wslPreview = & $wslInstaller -Profile server_wsl -Resume -Plan -NoRestartT3 6>&1 | Out-String
            Assert-True ($wslPreview -match 'Linux user: fixture' -and $wslPreview -match 'Distribution: Ubuntu-24.04' -and
                $wslPreview -match 'Ubuntu runtimes: Node\.js, Python' -and $wslPreview -match 'Agent tools: gh, codex' -and
                $wslPreview -match '04\. Configuring Windows-side tools' -and
                $wslPreview -match 'WSL build worker at Windows login' -and $wslPreview -match 'T3 Code desktop' -and
                $wslPreview -match 'GitHub Actions runner' -and $wslPreview -match 'T3 Code restart: disabled') 'WSL resume plan omitted saved selections'
            Assert-Throws { & $wslInstaller -Profile server_wsl -Resume -Plan -DistroName Ubuntu-22.04 } 'must match the saved distribution'
            Assert-True ((Get-FileHash -LiteralPath $wslStatePath).Hash -eq $before) 'WSL preview changed saved setup'
            $wslEnabled = $false
            function Start-Process {
                param($FilePath, $ArgumentList, $Verb, [switch]$Wait, [switch]$PassThru)
                Assert-True ($FilePath -eq 'wsl.exe' -and ($ArgumentList -join ' ') -eq '--install --no-distribution' -and
                    $Verb -eq 'RunAs' -and $Wait -and $PassThru) 'Unexpected WSL enablement command'
                return [pscustomobject]@{ ExitCode = 3010 }
            }
            function Get-Command {
                [CmdletBinding()]
                param([string]$Name, $CommandType)
                if ($Name -eq 'winget.exe') { return [pscustomobject]@{ Source = 'winget.exe' } }
                Microsoft.PowerShell.Core\Get-Command @PSBoundParameters
            }
            function wsl.exe {
                if (($args -join ' ') -eq '--update' -and $wslUpgradeExit -eq -1978335188) {
                    throw 'Fixture reached WSL update after a partial WinGet failure'
                }
                Assert-True (($args -join ' ') -eq '--status') 'Ubuntu preparation ran after a failed Windows upgrade'
                $global:LASTEXITCODE = if ($wslEnabled) { 0 } else { 1 }
            }
            function winget.exe {
                if ($args[0] -eq '--version') {
                    $global:LASTEXITCODE = 0
                    return 'v1.12.0'
                }
                Assert-True ($args[0] -eq 'upgrade' -and $args -contains '--all') 'WSL setup skipped the bulk upgrade'
                $global:LASTEXITCODE = $wslUpgradeExit
            }
            $wslState | ConvertTo-Json | Set-Content -LiteralPath $wslStatePath -Encoding UTF8
            $resumeCommand = "powershell.exe -NoProfile -ExecutionPolicy Bypass -File '$wslInstaller' -Resume"
            $restartLines = @(& $wslInstaller -Profile server_wsl -Resume 6>&1 | ForEach-Object { [string]$_ })
            $restartTranscript = $restartLines -join "`n"
            Assert-True ($restartTranscript -match '\[RESTART REQUIRED\] Finish enabling WSL' -and
                $restartTranscript -notmatch '\[1/3\]|setup complete') "WSL enablement did not pause before the numbered phases: $restartTranscript"
            Assert-True ($resumeCommand -in $restartLines) 'WSL enablement did not print the exact resume command'
            $phase = (Get-Content -LiteralPath $wslStatePath -Raw | ConvertFrom-Json).Phase
            Assert-True ($phase -eq 'restart-required') "WSL enablement recorded $phase instead of restart-required"
            $wslEnabled = $true
            foreach ($case in @(@{ Code = -1978335188; Phase = 'applying'; Error = 'Fixture reached WSL update' },
                                @{ Code = 17; Phase = 'applying'; Error = 'WinGet package upgrade failed \(exit code 17\)' },
                                @{ Code = 3010; Phase = 'restart-required'; Error = 'requires a Windows restart' })) {
                $wslState | ConvertTo-Json | Set-Content -LiteralPath $wslStatePath -Encoding UTF8
                $wslUpgradeExit = $case.Code
                $setupOutput = [Collections.Generic.List[string]]::new()
                Assert-Throws {
                    & $wslInstaller -Profile server_wsl -Resume 6>&1 | ForEach-Object { $setupOutput.Add([string]$_) }
                } $case.Error
                $phase = (Get-Content -LiteralPath $wslStatePath -Raw | ConvertFrom-Json).Phase
                Assert-True ($phase -eq $case.Phase) "WSL setup recorded $phase after WinGet exit $($case.Code)"
                Assert-True (($resumeCommand -in $setupOutput) -eq ($case.Phase -eq 'restart-required')) 'WSL setup did not report the matching restart instructions'
                $transcript = $setupOutput -join "`n"
                Assert-True ($transcript -match '\[OK\] WSL is enabled' -and
                    $transcript -match '33% \[1/3\] Updating installed Windows packages' -and
                    $transcript -notmatch 'Ubuntu WSL setup complete') 'Interrupted WSL setup lost progress or reported completion'
                Assert-True (($transcript -match '\[RESTART REQUIRED\]') -eq ($case.Phase -eq 'restart-required')) 'WSL step output misrepresented the restart outcome'
            }
        }
    } finally {
        foreach ($name in @('Get-CimInstance', 'Get-PSDrive', 'Get-Volume', 'Join-Path', 'Invoke-RestMethod', 'Invoke-WebRequest', 'wsl.exe', 'Read-Host')) {
            Remove-Item "Function:\$name"
        }
        Remove-Variable AgentInstallerTestRevision, AgentInstallerTestArchives, AgentInstallerTestCalls, AgentInstallerTestFailure, AgentInstallerTestRequests, AgentInstallerTestCompletions, AgentInstallerTestRetentions, AgentInstallerTestEntryRoots, AgentInstallerTestRebootRequired, AgentInstallerTestRestartCalls, AgentInstallerTestNeedsShell, AgentInstallerTestShellOptions -Scope Global
    }

    # Real bundle copies only touch a private fake home; supporting files are preserved.
    $source = Join-Path $temporary 'source skill'
    $destination = Join-Path $env:USERPROFILE '.agents\skills\example'
    New-Item -ItemType Directory -Path (Join-Path $source 'references') -Force | Out-Null
    Set-Content -LiteralPath (Join-Path $source 'SKILL.md') -Value "metadata:`n  managed-by: basaltwater"
    Set-Content -LiteralPath (Join-Path $source 'references\guide.md') -Value 'first version'
    New-Item -ItemType Directory -Path (Join-Path $source 'scripts\__pycache__') -Force | Out-Null
    Set-Content -LiteralPath (Join-Path $source 'scripts\__pycache__\helper.cpython-315.pyc') -Value 'generated cache'
    Set-Content -LiteralPath (Join-Path $source 'scripts\legacy.pyc') -Value 'generated cache'
    Install-NativeSkill $source $destination -Plan
    Assert-True (-not (Test-Path -LiteralPath $destination)) 'Plan wrote a skill catalog'
    Install-NativeSkill $source $destination
    Assert-True (-not (Test-Path -LiteralPath (Join-Path $destination 'scripts'))) 'Generated Python caches were installed as skill resources'
    Set-Content -LiteralPath (Join-Path $destination 'personal.txt') -Value 'keep'
    Set-Content -LiteralPath (Join-Path $source 'references\guide.md') -Value 'second version'
    & {
        function Copy-Item {
            param($LiteralPath, $Destination, [switch]$Force)
            if ($LiteralPath -like '*references\guide.md') {
                [IO.File]::WriteAllText($Destination, 'partial interrupted copy')
                throw 'simulated interrupted skill copy'
            }
            Microsoft.PowerShell.Management\Copy-Item -LiteralPath $LiteralPath -Destination $Destination -Force:$Force
        }
        Assert-Throws { Install-NativeSkill $source $destination } 'interrupted skill copy'
    }
    Assert-True ((Get-Content -LiteralPath (Join-Path $destination 'references\guide.md')) -eq 'first version') 'Interrupted skill copy replaced the managed file'
    Assert-True (@(Get-ChildItem -LiteralPath $destination -Recurse -Filter '*.tmp').Count -eq 0) 'Interrupted skill copy left temporary files'
    Install-NativeSkill $source $destination
    Assert-True ((Get-Content -LiteralPath (Join-Path $destination 'references\guide.md')) -eq 'second version') 'Managed reference was not refreshed'
    Set-Content -LiteralPath (Join-Path $destination 'references\guide.md') -Value 'personal edit'
    Assert-Throws { Install-NativeSkill $source $destination } 'personal or modified'
    Remove-Item -LiteralPath (Join-Path $source 'references\guide.md')
    $script:InventoryWriter = ${function:Write-NativeSkillInventory}
    function Write-NativeSkillInventory([string]$path, [hashtable]$files, [switch]$Complete) {
        & $script:InventoryWriter $path $files -Complete:$Complete
        throw 'interrupted after inventory checkpoint'
    }
    Assert-Throws { Install-NativeSkill $source $destination } 'interrupted after inventory checkpoint'
    Set-Item Function:\Write-NativeSkillInventory $script:InventoryWriter
    Install-NativeSkill $source $destination
    Assert-True ((Get-Content -LiteralPath (Join-Path $destination 'references\guide.md')) -eq 'personal edit') 'Modified obsolete resource was removed'
    Assert-True ((Get-Content -LiteralPath (Join-Path $destination 'personal.txt')) -eq 'keep') 'Personal file was removed'
    @{ Version = 1; Files = @{ '..\outside.txt' = @('A' * 64) } } | ConvertTo-Json -Depth 4 |
        Set-Content -LiteralPath (Join-Path $destination '.basaltwater-windows-files.json')
    Assert-Throws { Install-NativeSkill $source $destination } 'Invalid skill inventory'

    # A directory junction must not redirect writes outside the skill catalog.
    $junction = Join-Path $temporary 'linked catalog'
    New-Item -ItemType Junction -Path $junction -Target $source | Out-Null
    try { Assert-Throws { Install-NativeSkill $source (Join-Path $junction 'example') } 'linked skill path' }
    finally { [IO.Directory]::Delete($junction) }

    # Exercise the complete tool workflow without invoking any actual installer/provider.
    # Stage a copy so real skill admission also works from an external checkout.
    $setupSource = Join-Path $temporary 'setup-source'
    $setupCommon = Join-Path $setupSource 'common'
    New-Item -ItemType Directory -Path $setupCommon -Force | Out-Null
    Copy-Item -LiteralPath (Join-Path $repo 'common\agent_skills') -Destination $setupCommon -Recurse
    Copy-Item -LiteralPath (Join-Path $repo 'windows') -Destination $setupSource -Recurse
    Copy-Item -LiteralPath (Join-Path $repo 'pyproject.toml') -Destination $setupSource
    function Ensure-Winget { $script:EnsureCalls++ }
    function Update-WingetPackages {
        Assert-True ($script:EnsureCalls -eq ($script:UpgradeCalls + 1)) 'Bulk upgrade ran before WinGet was available'
        $script:UpgradeCalls++
    }
    function Install-NativeShellIntegration($Source, $StorageRoot, [switch]$Plan) { }
    function Update-NativePath { }
    function Add-NativeUserPath([string]$directory) { $script:AddedPaths += $directory }
    function Get-NativeCommand([string]$name) {
        if ($script:Tools.ContainsKey($name)) { return $script:Tools[$name] }
        return $null
    }
    function Get-NativePortableCommand { return $null }
    & {
        function Get-Process { return [pscustomobject]@{ Path = $script:CodexProcessPath } }
        $prefix = Join-Path $temporary 'npm fixture'
        foreach ($relative in @('codex', '.codex-old')) {
            $script:CodexProcessPath = Join-Path $prefix "node_modules\@openai\$relative\vendor\codex-code-mode-host.exe"
            Assert-True (Test-NativeNpmCodexInUse $prefix) 'Managed Codex helper was overlooked'
        }
        $script:CodexProcessPath = Join-Path $prefix 'node_modules\@openai\codex-preview\codex.exe'
        Assert-True (-not (Test-NativeNpmCodexInUse $prefix)) 'Unrelated Codex installation blocked update'
    }
    $script:CodexBusy = $false
    function Test-NativeNpmCodexInUse { return $script:CodexBusy }
    function Get-NativeT3Desktop { if ($script:Desktop) { return 'C:\apps\T3 Code.exe' }; return $null }
    function Get-NativeGitBash { return 'C:\Git\bin\bash.exe' }
    function Ensure-WingetPackage([string]$packageId, [string]$label) {
        Assert-True ($script:UpgradeCalls -eq $script:EnsureCalls -and $script:UpgradeCalls -gt 0) 'Selected tool install ran before the bulk upgrade'
        $script:Packages += $packageId
        if ($script:FailPackage) { throw 'simulated package failure' }
        switch ($packageId) {
            'Git.Git' { $script:Tools.git = 'Mock-Version' }
            'GitHub.cli' { $script:Tools.gh = 'Mock-Version' }
            'OpenJS.NodeJS.LTS' { $script:Tools.node = 'Mock-Version'; $script:Tools.npm = 'Mock-Npm' }
            'astral-sh.uv' { $script:Tools.uv = 'Mock-Uv' }
            'GoLang.Go' { $script:Tools.go = 'Mock-Version' }
            'Schniz.fnm' { $script:Tools.fnm = 'Mock-Version' }
            'Anthropic.ClaudeCode' { $script:Tools.claude = 'Mock-Version' }
            'T3Tools.T3Code' { $script:Desktop = $true }
            default { throw "Unexpected package: $packageId" }
        }
    }
    function Mock-Version { $global:LASTEXITCODE = $script:VersionExit; 'test version' }
    $script:OpenCodeVersion = 'opencode v2.5.1'
    $script:AgyHealthy = $true
    $script:CodexProbeFails = $false
    function Invoke-NativeHealthProbes([object[]]$Requests) { foreach ($request in $Requests) { Invoke-NativeHealthProbe @request } }
    function Invoke-NativeHealthProbe($Command, $Provider) {
        $state = 'ok'
        $detail = 'fixture version'
        switch ($Provider) {
            { $_ -in @('codex','opencode') } {
                Assert-True ($Command -eq (Join-Path $env:APPDATA "npm\$Provider.cmd")) 'Setup did not verify the managed npm shim'
                if (-not (Test-Path -LiteralPath $Command -PathType Leaf)) { $state = 'missing' }
                if ($Provider -eq 'codex' -and $script:CodexProbeFails) { $state = 'failed' }
                if ($Provider -eq 'opencode') {
                    $detail = $script:OpenCodeVersion
                    if ($detail -ne 'opencode v2.5.1') { $state = 'failed'; $detail = 'Expected stable OpenCode 2.x' }
                }
            }
            'claude' { Assert-True ($Command -eq 'Mock-Version') 'Setup probed the wrong Claude Code executable' }
            'antigravity' {
                Assert-True ($Command -eq 'C:\fixture\agy.exe') 'Setup probed the wrong Antigravity executable'
                if (-not $script:AgyHealthy) { $state = 'failed' }
            }
            default { throw "Unexpected provider probe: $Provider" }
        }
        return [pscustomobject]@{ State = $state; Detail = $detail }
    }
    function Mock-Npm {
        $script:NpmCalls += ,$args
        $global:LASTEXITCODE = $script:NpmExit
        if ($script:NpmExit -eq 0) {
            $tool = if ($args[-1] -eq '@openai/codex') { 'codex' } else { 'opencode' }
            New-Item -ItemType File -Path (Join-Path $args[-2] "$tool.cmd") -Force | Out-Null
        }
    }
    function Mock-Uv {
        $global:LASTEXITCODE = 0
        if ($args[0] -eq 'python') {
            Assert-True ($args -contains '--no-config' -and -not $env:UV_PYTHON) 'Host Python adopted a project configuration/request'
            $script:UvCalls += ,$args
            $global:LASTEXITCODE = $script:UvExit
        }
        if ($args.Count -ge 2 -and $args[1] -eq 'dir') { return (Join-Path $env:USERPROFILE '.local\bin') }
    }
    $script:EnsureCalls = 0; $script:UpgradeCalls = 0; $script:Packages = @(); $script:Tools = @{}; $script:Desktop = $false
    $script:AddedPaths = @(); $script:NpmCalls = @(); $script:NpmExit = 0
    $script:VersionExit = 0; $script:FailPackage = $false
    $script:UvCalls = @(); $script:UvExit = 0
    Assert-Throws { Invoke-NativeAgentSetup -Source $setupSource -Plan } 'requires -AgentTool'
    Invoke-NativeAgentSetup -Source $setupSource -AgentTool claude -Plan
    Assert-True ($script:NpmCalls.Count -eq 0) 'Claude-only plan selected npm providers'
    $agyPlan = Invoke-NativeAgentSetup -Source $setupSource -AgentTool antigravity -Plan 6>&1 | Out-String
    Assert-True ($agyPlan -match 'reuse agy.exe' -and $agyPlan -notmatch 'Node.js LTS') 'Antigravity-only plan selected the wrong tools'
    Invoke-NativeAgentSetup -Source $setupSource -AgentTool 'gh,codex,claude,opencode' -Node -Python -Go -NodeVersions -T3CodeDesktop -Sunshine -Plan
    Assert-True ($script:EnsureCalls -eq 0 -and $script:UpgradeCalls -eq 0 -and $script:Packages.Count -eq 0) 'Plan invoked a package manager'
    Assert-True (-not (Test-Path -LiteralPath (Join-Path $env:USERPROFILE '.claude'))) 'Plan changed the fake home'
    $transcript = Invoke-NativeAgentSetup -Source $setupSource -AgentTool 'gh,codex,claude,opencode' -Node -Python -Go -NodeVersions -T3CodeDesktop 6>&1 | Out-String
    Assert-True ($transcript -match '\[1/10\] Updating installed Windows packages' -and
        $transcript -match '100% \[10/10\] Installing basaltw and shell integration' -and
        $transcript -match '\[OK\] Step completed in \d+\.\d+s' -and $transcript -match 'test version') 'Native setup lost progress, timings or tool output'
    Assert-True ($script:Packages.Count -eq 8) 'Fresh setup missed a selected native package'
    Assert-True ($script:NpmCalls.Count -eq 2) 'Fresh setup missed npm providers'
    Assert-True ($script:NpmCalls[1][-1] -eq '@opencode/cli@latest') 'Expected the stable OpenCode 2 channel'
    $script:Packages = @()
    Invoke-NativeAgentSetup -Source $setupSource -AgentTool claude
    Assert-True ($script:UpgradeCalls -eq 2) 'Setup rerun skipped the bulk upgrade'
    Assert-True ($script:NpmCalls.Count -eq 2) 'Claude-only setup installed Codex or OpenCode'
    Assert-True ($script:Packages -notcontains 'Anthropic.ClaudeCode') 'Claude-only setup replaced an existing executable'
    Assert-True ($script:NpmCalls[0] -contains '--prefix') 'npm install was not scoped to the user prefix'
    Assert-True (Test-Path -LiteralPath (Join-Path $env:USERPROFILE '.claude\skills\basaltwater-subagents\references\t3-orchestration.md')) 'Claude supporting resources were not copied'
    Assert-True (Test-Path -LiteralPath (Join-Path $env:USERPROFILE '.agents\skills\basaltwater-windows-workspace\SKILL.md')) 'Windows workspace guidance was not installed'
    $pinnedProject = Join-Path $temporary 'project with Python pin'
    New-Item -ItemType Directory -Path $pinnedProject | Out-Null
    Set-Content -LiteralPath (Join-Path $pinnedProject '.python-version') -Value '3.12'
    $savedPythonRequest = $env:UV_PYTHON
    Push-Location -LiteralPath $pinnedProject
    try {
        $env:UV_PYTHON = '3.11'
        Invoke-NativeAgentSetup -Source $setupSource -AgentTool codex -Python
        Assert-True ($env:UV_PYTHON -eq '3.11' -and $script:UvCalls[-2] -contains '--default') 'Host setup changed the caller Python request'
        $script:UvExit = 23
        Assert-Throws { Invoke-NativeAgentSetup -Source $setupSource -AgentTool codex -Python } 'Python installation failed'
        Assert-True ($env:UV_PYTHON -eq '3.11') 'Python failure lost the caller request'
    } finally {
        $script:UvExit = 0
        $env:UV_PYTHON = $savedPythonRequest
        Pop-Location
    }
    $script:Packages = @(); $script:NpmCalls = @()
    Invoke-NativeAgentSetup -Source $setupSource -AgentTool codex -T3CodeDesktop
    Assert-True ($script:Packages.Count -eq 4 -and $script:NpmCalls.Count -eq 1 -and
        $script:Packages -contains 'T3Tools.T3Code') 'Rerun skipped selected package/provider reconciliation'
    $script:AgyInstalls = 0
    function Invoke-NativeAntigravityInstaller {
        $script:AgyInstalls++
        $script:Tools['agy.exe'] = 'C:\fixture\agy.exe'
    }
    $script:Packages = @(); $script:NpmCalls = @()
    Invoke-NativeAgentSetup -Source $setupSource -AgentTool antigravity
    Invoke-NativeAgentSetup -Source $setupSource -AgentTool antigravity
    Assert-True ($script:AgyInstalls -eq 1 -and $script:NpmCalls.Count -eq 0 -and
        $script:Packages -notcontains 'OpenJS.NodeJS.LTS') 'Antigravity setup reinstalled an existing executable or pulled in Node'
    $script:AgyHealthy = $false
    Assert-Throws { Invoke-NativeAgentSetup -Source $setupSource -AgentTool antigravity } 'Antigravity CLI version check failed'
    Assert-True ($script:AgyInstalls -eq 1) 'Antigravity setup replaced a broken existing executable'
    $script:OpenCodeVersion = '1.19.6'
    Assert-Throws { Invoke-NativeAgentSetup -Source $setupSource -AgentTool opencode } 'Expected stable OpenCode 2'
    $legacy = Join-Path $env:APPDATA 'npm\node_modules\opencode-ai'
    New-Item -ItemType Directory -Path $legacy -Force | Out-Null
    $previousCalls = $script:NpmCalls.Count
    Assert-Throws { Invoke-NativeAgentSetup -Source $setupSource -AgentTool opencode } 'legacy opencode-ai'
    Assert-True ($script:NpmCalls.Count -eq $previousCalls) 'Legacy conflict must stop before npm installation'
    $script:CodexProbeFails = $true
    Assert-Throws { Invoke-NativeAgentSetup -Source $setupSource -AgentTool codex } 'version check failed'
    $script:CodexProbeFails = $false
    $script:CodexBusy = $true
    $previousCalls = $script:NpmCalls.Count
    $warning = Invoke-NativeAgentSetup -Source $setupSource -AgentTool codex 6>$null 3>&1 | Out-String
    Assert-True ($warning -match 'Codex npm update deferred' -and $script:NpmCalls.Count -eq $previousCalls) 'Active Codex package was updated'
    $script:CodexProbeFails = $true
    Assert-Throws { Invoke-NativeAgentSetup -Source $setupSource -AgentTool codex } 'version check failed.*Close Codex sessions'
    $script:CodexProbeFails = $false; $script:CodexBusy = $false
    $script:NpmExit = 23
    $warning = Invoke-NativeAgentSetup -Source $setupSource -AgentTool codex 6>$null 3>&1 | Out-String
    Assert-True ($warning -match 'npm update failed.*installed command passed') 'Failed update discarded the healthy installed provider'
    $script:CodexProbeFails = $true
    Assert-Throws { Invoke-NativeAgentSetup -Source $setupSource -AgentTool codex } 'version check failed.*npm exited with code 23'
    $script:CodexProbeFails = $false
    Remove-Item -LiteralPath (Join-Path $env:APPDATA 'npm\codex.cmd')
    Assert-Throws { Invoke-NativeAgentSetup -Source $setupSource -AgentTool codex } 'npm installation failed'
    $script:Tools = @{}; $script:FailPackage = $true
    Assert-Throws { Invoke-NativeAgentSetup -Source $setupSource -AgentTool codex } 'simulated package failure'
    & {
        function Update-WingetPackages { throw 'Opt-out ran the bulk upgrade' }
        function Ensure-WingetPackage([string]$PackageId) {
            Assert-True ($script:EnsureCalls -eq $script:UpgradeCalls + 1 -and $PackageId -eq 'Git.Git') 'Opt-out skipped WinGet readiness'
            throw 'missing package still attempted'
        }
        Assert-Throws { Invoke-NativeAgentSetup -Source $setupSource -AgentTool codex -SkipWingetUpgrade } 'missing package still attempted'
    }
    Assert-Throws { Invoke-NativeAgentSetup -Source $setupSource -AgentTool unsupported -Plan } 'Unsupported native agent tool'
    Write-Host 'Native agent workstation tests passed.'
} finally {
    $env:USERPROFILE = $savedProfile; $env:LOCALAPPDATA = $savedLocal
    $env:APPDATA = $savedAppData; $env:PATH = $savedPath
    $env:TEMP = $savedTemp; $env:TMP = $savedTmp
    $resolvedTemporary = [IO.Path]::GetFullPath($temporary)
    $tempRoot = [IO.Path]::GetFullPath($fixtureRoot).TrimEnd('\') + '\'
    if (-not $resolvedTemporary.StartsWith($tempRoot, [StringComparison]::OrdinalIgnoreCase)) { throw 'Unsafe test cleanup path' }
    [IO.Directory]::Delete('\\?\' + $resolvedTemporary, $true)
}

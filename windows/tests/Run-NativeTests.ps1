<# Manual CI checks for Windows PowerShell 5.1 and native artifact jobs. #>
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

function Assert-True([bool]$condition, [string]$message) {
    if (-not $condition) { throw $message }
}

function Assert-Throws([scriptblock]$action, [string]$pattern) {
    $caught = $null
    try { & $action | Out-Null } catch { $caught = $_ }
    if (-not $caught) { throw "Expected failure matching: $pattern" }
    if ($caught.Exception.Message -notmatch $pattern) {
        throw "Expected '$pattern'; received: $($caught.Exception.Message)"
    }
}

function Get-Receipts {
    $directory = Join-Path $env:LOCALAPPDATA 'Basaltwater\jobs'
    if (Test-Path -LiteralPath $directory) {
        foreach ($job in Get-ChildItem -LiteralPath $directory -Directory) {
            $receipt = Join-Path $job.FullName 'receipt.json'
            if (Test-Path -LiteralPath $receipt -PathType Leaf) { Get-Item -LiteralPath $receipt }
        }
    }
}

function Assert-NewReceipt([int]$before, [string]$state) {
    $receipts = @(Get-Receipts)
    Assert-True ($receipts.Count -eq $before + 1) "Expected one new job receipt"
    $latest = $receipts | Sort-Object CreationTimeUtc -Descending | Select-Object -First 1
    $record = Get-Content -LiteralPath $latest.FullName -Raw | ConvertFrom-Json
    Assert-True ($record.State -eq $state) "Expected receipt state '$state', got '$($record.State)'"
    return $record
}

$repo = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..\..')).Path
$testRoot = if ($env:RUNNER_TEMP) { $env:RUNNER_TEMP } else { [IO.Path]::GetTempPath() }
$temporary = Join-Path $testRoot ('basaltwater-windows-' + [guid]::NewGuid().ToString('N'))
$checkout = Join-Path $temporary 'checkout with spaces'
$credential = Join-Path $temporary 'token.dpapi'
$originalLocalAppData = $env:LOCALAPPDATA
New-Item -ItemType Directory -Path $temporary -Force | Out-Null

try {
    foreach ($file in @('install.ps1', 'windows\Bootstrap.Common.ps1', 'windows\tests\Run-WslTests.ps1',
                        'windows\Invoke-BasaltwaterJob.ps1',
                        'windows\Manage-Wsl.ps1', 'windows\Save-BasaltwaterToken.ps1',
                        'windows\Start-WslWorker.ps1', 'windows\examples\Smoke-Artifact.ps1')) {
        $tokens = $null
        $errors = $null
        [System.Management.Automation.Language.Parser]::ParseFile(
            (Join-Path $repo $file), [ref]$tokens, [ref]$errors) | Out-Null
        Assert-True ($errors.Count -eq 0) "PowerShell syntax errors in $file`: $errors"
    }

    $env:LOCALAPPDATA = Join-Path $temporary 'profile'
    New-Item -ItemType Directory -Path $env:LOCALAPPDATA -Force | Out-Null

    # Exercise bootstrap helpers without enabling WSL or changing a real distro.
    . (Join-Path $repo 'windows\Bootstrap.Common.ps1')
    $selection = [pscustomobject]@{ LinuxUser = 'agent'; Node = $true; Python = $true; Go = $true;
        AgentTool = @('gh', 'codex') }
    $setupArguments = @(Get-UbuntuSetupArguments $selection)
    Assert-True (($setupArguments -join ' ') -ceq (
        '--system-type server_wsl --username agent --machine wsl --refresh-packages ' +
        '--node --python --go --agent-tool gh --agent-tool codex')) 'WSL setup lost saved selections'
    $minimalSelection = [pscustomobject]@{ LinuxUser = 'agent'; Node = $false; Python = $false; Go = $false;
        AgentTool = @() }
    Assert-True (((Get-UbuntuSetupArguments $minimalSelection) -join ' ') -ceq
        '--system-type server_wsl --username agent --machine wsl --refresh-packages') 'WSL setup added unselected tools'
    $tokens = $null
    $errors = $null
    $installerAst = [System.Management.Automation.Language.Parser]::ParseFile(
        (Join-Path $repo 'install.ps1'), [ref]$tokens, [ref]$errors)
    foreach ($name in @('Invoke-Checked', 'Select-Distro', 'Ensure-UbuntuPython',
                        'Initialize-DistroSelection', 'Ensure-Distro', 'Ensure-UbuntuConfiguration')) {
        $definition = $installerAst.Find({
            param($node)
            $node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq $name
        }, $true)
        Assert-True ($null -ne $definition) "Missing installer helper: $name"
        Invoke-Expression $definition.Extent.Text
    }
    function Save-State($value) { $script:CapturedDistro = $value.Distro }
    function global:wsl.exe {
        param([Parameter(ValueFromRemainingArguments=$true)][string[]]$Arguments)
        $global:LASTEXITCODE = 0
        $global:BootstrapCalls += ,$Arguments
        if (($Arguments -join ' ') -eq '--list --online') {
            $catalog = "NAME FRIENDLY NAME`nUbuntu-24.04 Ubuntu 24.04 LTS`nUbuntu-26.04 Ubuntu 26.04 LTS`nUbuntu-26.10-Preview Ubuntu preview`n"
            return ($catalog.ToCharArray() -join ([string][char]0))
        }
        Assert-True (($Arguments -join ' ') -match '--user root --exec /usr/bin/') 'Bootstrap must use Ubuntu root/system executables'
        if ($Arguments -contains '/usr/bin/python3') {
            $global:LASTEXITCODE = if (-not $global:BootstrapPythonInstalled) { 127 } elseif ($global:BootstrapOldPython) { 2 } else { 0 }
            return
        }
        if ($Arguments -contains 'install') { $global:BootstrapPythonInstalled = $true }
        if ($global:BootstrapPackageFailure) { $global:LASTEXITCODE = 17 }
    }
    try {
        $state = [pscustomobject]@{ Distro = '' }
        $global:BootstrapCalls = @()
        $global:BootstrapPythonInstalled = $false
        $global:BootstrapOldPython = $false
        $global:BootstrapPackageFailure = $false
        Select-Distro
        Assert-True ($state.Distro -eq 'Ubuntu-26.04') 'Stable selection failed with null-padded catalog/preview name'
        Assert-True ($CapturedDistro -eq $state.Distro) 'Selected distro was not saved'
        $global:BootstrapCalls = @()
        Ensure-UbuntuPython
        Assert-True ($global:BootstrapPythonInstalled) 'Fresh bootstrap did not install missing Python'
        Assert-True ($global:BootstrapCalls.Count -eq 4) 'Missing Python should trigger probe, apt update/install, and verification'
        Assert-True ($global:BootstrapCalls[1] -contains 'APT::Update::Error-Mode=any') 'Bootstrap could accept a partial package index update'
        Assert-True ($global:BootstrapCalls[2] -contains '--no-remove' -and
            $global:BootstrapCalls[2] -contains 'DPkg::Lock::Timeout=300' -and
            $global:BootstrapCalls[2] -contains 'Dpkg::Options::=--force-confold') 'Bootstrap lacked normal Ubuntu package safeguards'
        $global:BootstrapCalls = @()
        Ensure-UbuntuPython
        Assert-True ($global:BootstrapCalls.Count -eq 1) 'Existing Python should skip apt bootstrap'
        $global:BootstrapCalls = @()
        $global:BootstrapOldPython = $true
        Assert-Throws { Ensure-UbuntuPython } 'Python 3.11 or newer'
        Assert-True ($global:BootstrapCalls.Count -eq 1) 'Unsupported Python must stop before apt or source preparation'
        $global:BootstrapOldPython = $false
        $global:BootstrapPythonInstalled = $false
        $global:BootstrapPackageFailure = $true
        $global:BootstrapCalls = @()
        Assert-Throws { Ensure-UbuntuPython } 'package index failed'
        Assert-True ($global:BootstrapCalls.Count -eq 2) 'Bootstrap used stale package indexes after an update failure'
    } finally {
        Remove-Item Function:\wsl.exe
        Remove-Item Function:\Save-State
        Remove-Item Function:\Select-Distro
        Remove-Item Function:\Ensure-UbuntuPython
        Remove-Variable BootstrapCalls, BootstrapPythonInstalled, BootstrapOldPython, BootstrapPackageFailure -Scope Global -ErrorAction SilentlyContinue
    }

    # Recover state using serialized snapshots, with every WSL operation mocked.
    function Save-State($value) {
        if ($script:InterruptOwnershipSave -and $value.DistroOwned) {
            throw 'simulated interrupted ownership save'
        }
        $script:SavedSetup = $value | ConvertTo-Json
    }
    function global:wsl.exe {
        param([Parameter(ValueFromRemainingArguments=$true)][string[]]$Arguments)
        $global:LASTEXITCODE = 0
        $script:RecoveryCalls += ,$Arguments
        switch ($Arguments[0]) {
            '--list' {
                if ($Arguments -contains '--quiet') {
                    if ($script:DistroInstalled) { return 'Ubuntu-26.04' }
                } else { return 'Ubuntu-26.04 Ubuntu 26.04 LTS' }
                return
            }
            '--install' { $script:DistroInstalled = $true; return }
            '--terminate' {
                if ($script:RestartFailure) { throw 'simulated interrupted restart' }
                Assert-True ($Arguments[1] -eq $state.Distro) 'Restart targeted another distro'
                $script:PidOne = $script:PostRestartPidOne
                return
            }
        }
        if ($Arguments -contains 'configure') {
            $saved = $script:SavedSetup | ConvertFrom-Json
            Assert-True $saved.RestartRequired 'Restart intent was not saved before configure'
            return $script:ConfigureResult
        }
        if ($Arguments -contains '/proc/1/comm') { return $script:PidOne }
        throw "Unexpected WSL recovery operation: $Arguments"
    }
    try {
        $DistroName = ''
        $script:InterruptOwnershipSave = $false
        $state = [pscustomobject]@{ Distro = 'Ubuntu-26.04'; LinuxUser = 'agent'; DistroLocation = '' }
        $script:RecoveryCalls = @()
        $script:DistroInstalled = $true
        Initialize-DistroSelection
        Assert-Throws { Ensure-Distro } 'not explicitly selected'
        Assert-True ($script:RecoveryCalls.Count -eq 1) 'Legacy state mutated an unconfirmed distro'
        $DistroName = 'Ubuntu-24.04'
        Assert-Throws { Initialize-DistroSelection } 'must match'
        $DistroName = $state.Distro
        Initialize-DistroSelection
        Ensure-Distro
        Assert-True ($state.DistroSelection -eq 'explicit') 'Explicit legacy recovery was not saved'

        $DistroName = ''
        $state.DistroSelection = 'automatic'
        Assert-Throws { Ensure-Distro } 'not explicitly selected'
        $script:DistroInstalled = $false
        Save-State $state
        $script:InterruptOwnershipSave = $true
        Assert-Throws { Ensure-Distro } 'interrupted ownership save'
        $state = $script:SavedSetup | ConvertFrom-Json
        Assert-Throws { Ensure-Distro } 'not explicitly selected'
        $script:InterruptOwnershipSave = $false
        $script:DistroInstalled = $false
        Ensure-Distro
        $state = $script:SavedSetup | ConvertFrom-Json
        Assert-True $state.DistroOwned 'Successful installation did not persist ownership'
        $script:RecoveryCalls = @()
        Ensure-Distro
        Assert-True ($script:RecoveryCalls.Count -eq 1) 'Owned distro was installed again on resume'

        $script:ConfigureResult = 'CHANGED'
        $script:PidOne = 'init'
        $script:RestartFailure = $true
        Assert-Throws { Ensure-UbuntuConfiguration '/source/wsl_prepare.py' } 'interrupted restart'
        $state = $script:SavedSetup | ConvertFrom-Json
        Assert-True $state.RestartRequired 'Interrupted restart lost recovery intent'
        $script:RestartFailure = $false
        $script:ConfigureResult = 'UNCHANGED'
        $script:PostRestartPidOne = 'init'
        Assert-Throws { Ensure-UbuntuConfiguration '/source/wsl_prepare.py' } 'did not start with systemd'
        $state = $script:SavedSetup | ConvertFrom-Json
        Assert-True $state.RestartRequired 'Restart intent was cleared before systemd readiness'
        $script:PostRestartPidOne = 'systemd'
        $script:PidOne = 'systemd'
        $script:RecoveryCalls = @()
        Ensure-UbuntuConfiguration '/source/wsl_prepare.py'
        Assert-True (@($script:RecoveryCalls | Where-Object { $_[0] -eq '--terminate' }).Count -eq 1) 'Resume skipped pending restart after UNCHANGED'
        Assert-True ($script:RecoveryCalls[-1] -contains '/proc/1/comm') 'PID 1 was not checked after restart'
        Assert-True (-not $state.RestartRequired) 'Successful restart did not clear intent'
        $script:RecoveryCalls = @()
        Ensure-UbuntuConfiguration '/source/wsl_prepare.py'
        Assert-True (@($script:RecoveryCalls | Where-Object { $_[0] -eq '--terminate' }).Count -eq 0) 'Unchanged ready distro restarted unnecessarily'
        $script:PidOne = 'init'
        $script:RecoveryCalls = @()
        Ensure-UbuntuConfiguration '/source/wsl_prepare.py'
        Assert-True (@($script:RecoveryCalls | Where-Object { $_[0] -eq '--terminate' }).Count -eq 1) 'Legacy stale PID1 was not restarted'
    } finally {
        foreach ($name in @('wsl.exe', 'Save-State', 'Invoke-Checked', 'Initialize-DistroSelection',
                            'Ensure-Distro', 'Ensure-UbuntuConfiguration')) {
            Remove-Item "Function:\$name"
        }
    }

    function global:Get-CimInstance {
        param([string]$ClassName)
        if ($ClassName -ne 'Win32_OperatingSystem') { throw 'Unexpected CIM query' }
        return [pscustomobject]@{ ProductType = 1; BuildNumber = 26100 }
    }
    function global:Get-PSDrive {
        param([string]$Name)
        return [pscustomobject]@{ Free = 100GB }
    }
    function global:wsl.exe {
        param([Parameter(ValueFromRemainingArguments=$true)][string[]]$Arguments)
        $global:LASTEXITCODE = 0
        if ($Arguments[0] -eq '--version') { return }
        Assert-True ($Arguments[0] -eq '--distribution' -and $Arguments[1] -eq 'Ubuntu-26.04') 'Qualification targeted the wrong distro'
        if ($Arguments -contains 'uname') { return '6.6.87-microsoft-standard-WSL2' }
        if ($Arguments -contains '/etc/os-release') { return 'ID=ubuntu' }
        if ($Arguments -contains '/proc/1/comm') { return 'systemd' }
        if ($Arguments -contains 'wslpath') { return '/mnt/c/checkout with spaces' }
        if ($Arguments -contains '--dry-run') { return }
        if ($Arguments -contains '/bin/bash') {
            Assert-True (($Arguments -join ' ') -match '--user agent --exec /bin/bash -lc') 'Version checks must run as the saved non-root user in a login shell'
            $global:BasaltwaterWslVersionChecks = $Arguments[-1]
            if ($global:BasaltwaterWslToolBroken) { $global:LASTEXITCODE = 127 }
            return
        }
        if ($Arguments -contains 'unittest') { return }
        throw "Unexpected WSL qualification operation: $Arguments"
    }
    try {
        $plan = & (Join-Path $repo 'install.ps1') -Plan -BuildServer -AgentTool gh,codex 6>&1 | Out-String
        Assert-True ($plan -match 'Prerequisite: enable WSL if needed' -and
            $plan -match '01\. Updating installed Windows packages' -and
            $plan -match '\[DRY-RUN\] No setup steps were applied') 'Installer did not separate WSL enablement from the numbered dry run'
        Assert-True ($plan -match 'WSL build worker at Windows login') 'Installer plan did not show the selected build worker'
        Assert-True ($plan -match 'prune obsolete APT downloads') 'The WSL plan did not show Ubuntu package maintenance'
        Assert-Throws {
            & (Join-Path $repo 'install.ps1') -Plan -DistroName Debian
        } 'official stable Ubuntu WSL name'
        Assert-Throws {
            & (Join-Path $repo 'install.ps1') -Plan -AgentTool unsupported
        } 'Unsupported agent tool'
        Assert-Throws {
            & (Join-Path $repo 'install.ps1') -Plan -DistroLocation 'C:relative'
        } 'absolute Windows drive path'
        $runnerPlan = & (Join-Path $repo 'install.ps1') -Plan -CIRepository owner/repo -CIAllowedUser owner 6>&1 | Out-String
        Assert-True ($runnerPlan -match 'After the numbered phases: configure the GitHub Actions runner' -and
            $runnerPlan -notmatch '(?m)^  04\.') 'Runner plan did not show the GitHub Actions runner after the numbered phases'
        Assert-Throws {
            & (Join-Path $repo 'install.ps1') -Plan -CIRepository owner/repo -CIAllowedUser owner -CIRegisterWithGh -CIPromptToken
        } 'Choose RegisterWithGh'
        Assert-Throws {
            & (Join-Path $repo 'install.ps1') -Plan -UpdateSource
        } 'UpdateSource requires Resume'

        $setupDirectory = Join-Path $env:LOCALAPPDATA 'Basaltwater'
        New-Item -ItemType Directory -Path $setupDirectory -Force | Out-Null
        $qualificationState = [pscustomobject]@{
            Version = 1; Profile = 'server_wsl'; Revision = 'a' * 40; Source = $repo
            OwnerSid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
            Phase = 'complete'; Distro = 'Ubuntu-26.04'; LinuxUser = 'agent'
            Node = $true; Python = $true; Go = $true; AgentTool = @('gh', 'codex')
            BuildServer = $false; T3CodeDesktop = $false
        }
        $qualificationState | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $setupDirectory 'wsl-setup.json') -Encoding UTF8
        $wslTests = Join-Path $PSScriptRoot 'Run-WslTests.ps1'
        $global:BasaltwaterWslToolBroken = $false
        $global:BasaltwaterWslVersionChecks = ''
        & $wslTests | Out-Null
        foreach ($tool in @('git-lfs', 'cc', 'make', 'python3', 'node', 'npm', 'pnpm', 'python', 'uv', 'gh', 'codex')) {
            Assert-True ($global:BasaltwaterWslVersionChecks.Contains(" $tool --version")) "Qualification did not run $tool"
        }
        Assert-True ($global:BasaltwaterWslVersionChecks.Contains(' go version')) 'Qualification did not run Go'
        Assert-True (-not $global:BasaltwaterWslVersionChecks.Contains(' claude --version')) 'Qualification ran an unselected provider'
        $global:BasaltwaterWslToolBroken = $true
        Assert-Throws { & $wslTests } 'Installed Ubuntu WSL tool version check failed'
    } finally {
        Remove-Item Function:\wsl.exe
        Remove-Item Function:\Get-CimInstance
        Remove-Item Function:\Get-PSDrive
        Remove-Variable BasaltwaterWslVersionChecks, BasaltwaterWslToolBroken -Scope Global -ErrorAction SilentlyContinue
    }

    # Each job exports this entire fixture. Include the shipping smoke script
    # and the project inputs used by the native tests.
    & git.exe init --quiet $checkout
    Assert-True ($LASTEXITCODE -eq 0) 'Could not initialize the temporary Git checkout'
    $examples = Join-Path $checkout 'windows\examples'
    New-Item -ItemType Directory -Path $examples -Force | Out-Null
    Copy-Item -LiteralPath (Join-Path $repo 'windows\examples\Smoke-Artifact.ps1') -Destination $examples
    New-Item -ItemType Directory -Path (Join-Path $checkout 'ci') -Force | Out-Null
    Set-Content -LiteralPath (Join-Path $checkout 'ci\fail.ps1') -Value 'exit 23'
    Set-Content -LiteralPath (Join-Path $checkout 'ci\missing.ps1') -Value 'Write-Output no-artifact'
    Set-Content -LiteralPath (Join-Path $checkout 'ci\slow.ps1') -Value 'Start-Sleep -Seconds 6'
    Set-Content -LiteralPath (Join-Path $checkout 'ci\large-log.ps1') -Value "[Console]::Out.Write('x' * (50MB + 1))"
    Set-Content -LiteralPath (Join-Path $checkout 'ci\input.txt') -Value 'committed input'
    Set-Content -LiteralPath (Join-Path $checkout 'ci\snapshot.ps1') -Value @'
if (Test-Path -LiteralPath 'ci\untracked-input.txt') { throw 'Untracked input reached snapshot' }
Copy-Item -LiteralPath 'ci\input.txt' -Destination 'snapshot.txt'
'@
    Set-Content -LiteralPath (Join-Path $checkout 'ci\junction.ps1') -Value @'
$target = Join-Path (Split-Path -Parent $PSScriptRoot) '..\external artifact'
New-Item -ItemType Directory -Path $target -Force | Out-Null
Set-Content -LiteralPath (Join-Path $target 'artifact.txt') -Value 'outside checkout'
New-Item -ItemType Junction -Path (Join-Path (Split-Path -Parent $PSScriptRoot) 'redirect') -Target $target | Out-Null
'@
    & git.exe -C $checkout add -- ci windows/examples/Smoke-Artifact.ps1
    Assert-True ($LASTEXITCODE -eq 0) 'Could not stage native job fixtures'
    & git.exe -C $checkout -c user.name=BasaltwaterCI -c user.email=ci@example.invalid `
        commit --quiet -m 'Add native job fixtures'
    Assert-True ($LASTEXITCODE -eq 0) 'Could not commit native job fixtures'
    $revision = (& git.exe -C $checkout rev-parse HEAD | Select-Object -Last 1).Trim()
    $secure = ConvertTo-SecureString 'ci-only-token' -AsPlainText -Force
    ConvertFrom-SecureString $secure | Set-Content -LiteralPath $credential -Encoding ASCII
    $runner = Join-Path $repo 'windows\Invoke-BasaltwaterJob.ps1'
    $uri = 'https://upload.invalid/artifact'

    $global:BasaltwaterUploadCount = 0
    $global:BasaltwaterBadDigest = $false
    $global:BasaltwaterUploadStatus = 200
    $global:BasaltwaterUploadedText = ''
    function global:Invoke-WebRequest {
        param([switch]$UseBasicParsing, [string]$Method, [uri]$Uri,
              [string]$InFile, [string]$ContentType, [hashtable]$Headers,
              [int]$TimeoutSec, [int]$MaximumRedirection)
        if ($Method -ne 'Put' -or $Uri.Scheme -ne 'https') { throw 'Unexpected upload request' }
        if (-not $PSBoundParameters.ContainsKey('MaximumRedirection') -or $MaximumRedirection -ne 0) {
            throw 'Upload redirects must be disabled'
        }
        if ($Headers.Authorization -ne 'Bearer ci-only-token') { throw 'Upload authentication was lost' }
        $hash = (Get-FileHash -LiteralPath $InFile -Algorithm SHA256).Hash.ToLowerInvariant()
        if ($Headers['X-Artifact-SHA256'] -ne $hash) { throw 'Upload digest did not match artifact' }
        $global:BasaltwaterUploadCount++
        $global:BasaltwaterUploadedText = (Get-Content -LiteralPath $InFile -Raw).Trim()
        $acknowledged = if ($global:BasaltwaterBadDigest) { '0' * 64 } else { $hash }
        return [pscustomobject]@{ StatusCode = $global:BasaltwaterUploadStatus;
            Headers = @{ 'X-Artifact-SHA256' = $acknowledged } }
    }
    try {
        $before = @(Get-Receipts).Count
        & $runner -SourceDirectory $checkout -Revision $revision `
            -Script 'windows\examples\Smoke-Artifact.ps1' -Artifact 'out\wsl-smoke.txt' `
            -UploadUri $uri -CredentialFile $credential | Out-Null
        $record = Assert-NewReceipt $before 'uploaded'
        Assert-True ($record.Revision -eq $revision -and $record.SourceArchiveSha256 -match '^[0-9a-f]{64}$') 'Missing revision or snapshot identity'
        Assert-True ($global:BasaltwaterUploadCount -eq 1) 'Successful job did not upload'
        Assert-True (-not (Test-Path -LiteralPath (Join-Path $checkout 'out\wsl-smoke.txt'))) 'Job wrote an artifact to the live checkout'

        Set-Content -LiteralPath (Join-Path $checkout 'ci\input.txt') -Value 'dirty second input'
        Set-Content -LiteralPath (Join-Path $checkout 'ci\untracked-input.txt') -Value 'untracked input'
        Set-Content -LiteralPath (Join-Path $checkout '.git\info\attributes') -Value 'ci/input.txt export-ignore'
        $before = @(Get-Receipts).Count
        $snapshotOptions = @{ SourceDirectory = $checkout; Revision = $revision; Script = 'ci\snapshot.ps1';
            Artifact = 'snapshot.txt'; UploadUri = $uri; CredentialFile = $credential }
        & $runner @snapshotOptions | Out-Null
        Assert-NewReceipt $before 'uploaded' | Out-Null
        Assert-True ($global:BasaltwaterUploadedText -eq 'committed input') 'Artifact incorporated live checkout input'
        Assert-True ($global:BasaltwaterUploadCount -eq 2) 'Snapshot job did not upload'

        $before = @(Get-Receipts).Count
        try {
            Assert-Throws {
                & $runner -SourceDirectory $checkout -Revision $revision -Script 'ci\junction.ps1' `
                    -Artifact 'redirect\artifact.txt' -UploadUri $uri -CredentialFile $credential
            } 'contains a reparse point'
            Assert-NewReceipt $before 'failed' | Out-Null
            Assert-True ($global:BasaltwaterUploadCount -eq 2) 'Job-created artifact junction attempted upload'
        } finally {
            foreach ($receipt in Get-Receipts) {
                $junction = Join-Path $receipt.DirectoryName 'source\redirect'
                if (Test-Path -LiteralPath $junction) { [IO.Directory]::Delete($junction) }
            }
        }

        Set-Content -LiteralPath (Join-Path $checkout 'ci\untracked.ps1') -Value 'exit 0'
        $before = @(Get-Receipts).Count
        Assert-Throws {
            & $runner -SourceDirectory $checkout -Revision $revision -Script 'ci\untracked.ps1' `
                -Artifact 'out\untracked.txt' -UploadUri $uri -CredentialFile $credential
        } 'not tracked by the requested revision'
        Assert-True (@(Get-Receipts).Count -eq $before) 'Untracked script created a job receipt'

        Set-Content -LiteralPath (Join-Path $checkout 'ci\fail.ps1') -Value 'exit 24'
        $before = @(Get-Receipts).Count
        Assert-Throws {
            & $runner -SourceDirectory $checkout -Revision $revision -Script 'ci\fail.ps1' `
                -Artifact 'out\changed.txt' -UploadUri $uri -CredentialFile $credential
        } 'differs from the requested revision'
        Assert-True (@(Get-Receipts).Count -eq $before) 'Modified script created a job receipt'
        & git.exe -C $checkout restore -- ci/fail.ps1
        Assert-True ($LASTEXITCODE -eq 0) 'Could not restore native job fixture'

        $before = @(Get-Receipts).Count
        Assert-Throws {
            & $runner -SourceDirectory $checkout -Revision $revision -Script 'ci\fail.ps1' `
                -Artifact 'out\failed.txt' -UploadUri $uri -CredentialFile $credential
        } 'exited with code 23'
        Assert-NewReceipt $before 'failed' | Out-Null
        Assert-True ($global:BasaltwaterUploadCount -eq 2) 'Failed job attempted upload'

        $before = @(Get-Receipts).Count
        Assert-Throws {
            & $runner -SourceDirectory $checkout -Revision $revision -Script 'ci\missing.ps1' `
                -Artifact 'out\missing.txt' -UploadUri $uri -CredentialFile $credential
        } 'produced no artifact'
        Assert-NewReceipt $before 'failed' | Out-Null
        Assert-True ($global:BasaltwaterUploadCount -eq 2) 'Missing artifact attempted upload'

        $global:BasaltwaterBadDigest = $true
        $before = @(Get-Receipts).Count
        Assert-Throws {
            & $runner -SourceDirectory $checkout -Revision $revision `
                -Script 'windows\examples\Smoke-Artifact.ps1' -Artifact 'out\wsl-smoke.txt' `
                -UploadUri $uri -CredentialFile $credential
        } 'did not confirm the artifact SHA-256'
        Assert-NewReceipt $before 'failed' | Out-Null
        $global:BasaltwaterBadDigest = $false

        $global:BasaltwaterUploadStatus = 302
        $before = @(Get-Receipts).Count
        Assert-Throws {
            & $runner -SourceDirectory $checkout -Revision $revision `
                -Script 'windows\examples\Smoke-Artifact.ps1' -Artifact 'out\wsl-smoke.txt' `
                -UploadUri $uri -CredentialFile $credential
        } 'non-success status'
        Assert-NewReceipt $before 'failed' | Out-Null
        $global:BasaltwaterUploadStatus = 200

        $before = @(Get-Receipts).Count
        Assert-Throws {
            & $runner -SourceDirectory $checkout -Revision $revision `
                -Script 'windows\examples\Smoke-Artifact.ps1' -Artifact 'out\wsl-smoke.txt' `
                -UploadUri 'https://user:secret@upload.invalid/artifact' -CredentialFile $credential
        } 'must not contain credentials'
        Assert-True (@(Get-Receipts).Count -eq $before) 'Credential-bearing URL created a job receipt'

        $before = @(Get-Receipts).Count
        Assert-Throws {
            & $runner -SourceDirectory $checkout -Revision $revision -Script '..\outside.ps1' `
                -Artifact 'out\invalid.txt' -UploadUri $uri -CredentialFile $credential
        } 'Invalid job-relative path'
        Assert-True (@(Get-Receipts).Count -eq $before) 'Invalid path created a job receipt'

        $before = @(Get-Receipts).Count
        Assert-Throws {
            & $runner -SourceDirectory $checkout -Revision $revision -Script 'ci\slow.ps1' `
                -Artifact 'out\slow.txt' -UploadUri $uri -CredentialFile $credential `
                -TimeoutSeconds 1
        } 'exceeded 1 seconds'
        Assert-NewReceipt $before 'timed-out' | Out-Null
        Assert-True ($global:BasaltwaterUploadCount -eq 4) 'Timeout attempted upload'

        $before = @(Get-Receipts).Count
        Assert-Throws {
            & $runner -SourceDirectory $checkout -Revision $revision -Script 'ci\large-log.ps1' `
                -Artifact 'out\large-log.txt' -UploadUri $uri -CredentialFile $credential
        } 'exceeded 50 MiB of logs'
        Assert-NewReceipt $before 'failed' | Out-Null
        Assert-True ($global:BasaltwaterUploadCount -eq 4) 'Oversized log attempted upload'
    } finally {
        Remove-Item Function:\Invoke-WebRequest
        Remove-Variable BasaltwaterUploadCount, BasaltwaterBadDigest, BasaltwaterUploadStatus, BasaltwaterUploadedText -Scope Global -ErrorAction SilentlyContinue
    }

    $python = Get-Command python.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $python -or $python.Source -like '*\Microsoft\WindowsApps\python.exe') {
        throw 'Install Python 3.11+ and reopen the terminal before running the native suite'
    }
    & $python.Source -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)'
    if ($LASTEXITCODE -ne 0) { throw 'The native suite requires Python 3.11 or newer' }
    Push-Location -LiteralPath $repo
    try {
        & $python.Source -B -m unittest tests.test_cli_docs tests.test_doc_links
        if ($LASTEXITCODE -ne 0) { throw 'Native documentation checks failed' }
        & $python.Source -B -m unittest tests.test_agent_output -v
        if ($LASTEXITCODE -ne 0) { throw 'Native agent output-capture checks failed' }
        & $python.Source -B -m unittest discover -s windows/tests -p test_media_windows.py
        if ($LASTEXITCODE -ne 0) { throw 'Windows file-media contracts failed' }
    } finally { Pop-Location }

    & (Join-Path $PSScriptRoot 'Run-JobProcessTests.ps1')
    if (-not $?) { throw 'Native job process-tree tests failed' }
    & (Join-Path $PSScriptRoot 'Run-DevelopmentProcessTests.ps1')
    if (-not $?) { throw 'Native development process-tree tests failed' }
    & (Join-Path $PSScriptRoot 'Run-AgentWorkstationTests.ps1')
    if (-not $?) { throw 'Native agent workstation tests failed' }
    & (Join-Path $PSScriptRoot 'Run-StorageTests.ps1')
    if (-not $?) { throw 'Native storage cleanup tests failed' }
    & (Join-Path $PSScriptRoot 'Run-GitHubRunnerTests.ps1')
    if (-not $?) { throw 'GitHub runner offline qualification failed' }
    & (Join-Path $PSScriptRoot 'Run-MediaTests.ps1')
    if (-not $?) { throw 'Windows AV setup tests failed' }
    & (Join-Path $PSScriptRoot 'Run-OptionalToolsTests.ps1')
    if (-not $?) { throw 'Windows utility setup tests failed' }
    & (Join-Path $PSScriptRoot 'Run-CaptureTests.ps1')
    if (-not $?) { throw 'Windows capture/pacing contracts failed' }
    & pwsh.exe -NoProfile -File (Join-Path $PSScriptRoot 'Run-ProcessAudioTests.ps1')
    if ($LASTEXITCODE -ne 0) { throw 'Windows process-audio contracts failed' }
    & pwsh.exe -NoProfile -File (Join-Path $PSScriptRoot 'Run-WebhookTests.ps1')
    if ($LASTEXITCODE -ne 0) { throw 'Windows setup webhook tests failed' }
    Write-Host 'Native Windows qualification passed.'
} finally {
    $env:LOCALAPPDATA = $originalLocalAppData
    $resolvedTemporary = [IO.Path]::GetFullPath($temporary)
    $resolvedRoot = [IO.Path]::GetFullPath($testRoot).TrimEnd('\') + '\'
    if (-not $resolvedTemporary.StartsWith($resolvedRoot, [StringComparison]::OrdinalIgnoreCase)) {
        throw 'Refusing test cleanup outside the temporary root'
    }
    Remove-Item -LiteralPath $resolvedTemporary -Recurse -Force -ErrorAction SilentlyContinue
}

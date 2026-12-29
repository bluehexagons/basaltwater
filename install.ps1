<# Windows 11 bootstrap. Run as the intended coding/desktop account. #>
[CmdletBinding()]
param(
    [ValidateSet("server_wsl", "agent_windows")][string]$Profile = "server_wsl",
    [switch]$BuildServer,
    [switch]$T3CodeDesktop,
    [switch]$Node,
    [switch]$Python,
    [switch]$Go,
    [switch]$NodeVersions,
    [switch]$GameDev,
    [switch]$ShaderTools,
    [switch]$Godot,
    [switch]$MaterialMaker,
    [switch]$Blender,
    [switch]$AvTools,
    [switch]$ImageMagick,
    [switch]$RenderDoc,
    [switch]$ObsStudio,
    [switch]$Jq,
    [switch]$Sunshine,
    [string]$StorageRoot = '',
    [string]$StorageDrive = '',
    [string[]]$AgentTool = @(),
    [string]$LinuxUser = "",
    [string]$DistroName = "",
    [string]$DistroLocation = "",
    [ValidateSet("main", "dev")][string]$Channel = "main",
    [string]$Version = "",
    [string[]]$CIRepository = @(),
    [string]$CIOrganization = '',
    [string[]]$CIAllowedUser = @(),
    [string[]]$CILabel = @('windows-ci', 'basaltwater-wsl'),
    [string]$CIRunnerGroup = '',
    [switch]$CIRegisterWithGh,
    [string]$CIRegistrationTokenFile = '',
    [switch]$CIPromptToken,
    [switch]$Plan,
    [switch]$UpdateSource,
    [switch]$NoUpdateSource,
    [switch]$SkipWingetUpgrade,
    [switch]$NoRestartT3,
    [switch]$NoReboot,
    [switch]$Resume,
    [switch]$Codex,
    [switch]$Claude,
    [switch]$OpenCode,
    [switch]$Antigravity,
    [string[]]$NotifyWebhook,
    [ValidateSet('verbose','normal','warning','error','off')][string]$NotificationLevel,
    [string]$ProtectedWebhook
)

# Encrypt before the downloaded entrypoint writes its PowerShell relay script.
# Refresh already supplies current-user ciphertext from the invoking terminal.
if ($PSBoundParameters.ContainsKey('NotifyWebhook')) {
    if ($Profile -ne 'agent_windows' -or $PSBoundParameters.ContainsKey('ProtectedWebhook')) {
        throw 'NotifyWebhook requires the native Windows profile and cannot be combined with ProtectedWebhook.'
    }
    if (-not $NotifyWebhook) { throw 'Enter a webhook URL or use NotifyWebhook with a dash for hidden input.' }
    $protectedLinks = foreach ($link in $NotifyWebhook) {
        if (-not $link -or $link.Length -gt 4096) { throw 'Enter a webhook URL of at most 4096 characters.' }
        $webhookInput = if ($link -eq '-') { Read-Host 'Webhook URL or panel sender link' -AsSecureString }
            else { ConvertTo-SecureString $link -AsPlainText -Force }
        if (-not $webhookInput) { throw 'Enter a webhook URL.' }
        try {
            if (-not $webhookInput.Length -or $webhookInput.Length -gt 4096) { throw 'Enter a webhook URL of at most 4096 characters.' }
            ConvertFrom-SecureString $webhookInput -ErrorAction Stop
        } finally { $webhookInput.Dispose() }
    }
    # The native -File boundary accepts one argument. Commas separate ciphertext
    # only, so commas inside URLs and credentials survive unchanged.
    $ProtectedWebhook = $protectedLinks -join ','
    $null = $PSBoundParameters.Remove('NotifyWebhook')
    $PSBoundParameters['ProtectedWebhook'] = $ProtectedWebhook
}
if ($PSBoundParameters.ContainsKey('ProtectedWebhook') -and
    @($ProtectedWebhook.Split(',') | Where-Object { $_ -notmatch '\A[0-9a-f]{2,20000}\z' }).Count) {
    throw 'Invalid protected webhook links.'
}

function Invoke-InstallerScriptBlock([string]$Text, [Collections.IDictionary]$Options) {
    # A pasted download has no file path or script policy context. Relay through
    # the same installer in a child process, preserving typed flags and arrays.
    $forward = @{}
    foreach ($key in $Options.Keys) {
        $value = $Options[$key]
        if ($value -is [Management.Automation.SwitchParameter]) { $value = [bool]$value }
        $forward[$key] = $value
    }
    $temporary = Join-Path ([IO.Path]::GetTempPath()) ('basaltwater-' + [guid]::NewGuid().ToString('N') + '.ps1')
    $previousPreference = $ErrorActionPreference
    try {
        $payload = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes([Management.Automation.PSSerializer]::Serialize($forward)))
        $command = "`$options = [Management.Automation.PSSerializer]::Deserialize([Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('$payload'))); " +
            "& {`n" + $Text + "`n} @options; if (-not `$?) { exit 1 }"
        Set-Content -LiteralPath $temporary -Value $command -Encoding UTF8 -ErrorAction Stop
        $ErrorActionPreference = 'Continue'
        & (Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe') `
            -NoLogo -NoProfile -ExecutionPolicy Bypass -File $temporary 2>&1 | ForEach-Object { Write-Host "$_" }
        $code = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $previousPreference
        Remove-Item -LiteralPath $temporary -Force -ErrorAction SilentlyContinue
    }
    if ($code -ne 0) { throw "Windows setup failed (exit code $code)." }
}

if (-not $PSScriptRoot) {
    Invoke-InstallerScriptBlock $MyInvocation.MyCommand.Definition $PSBoundParameters
    return
}

$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest
$stateDirectory = Join-Path $env:LOCALAPPDATA "Basaltwater"
$statePath = Join-Path $stateDirectory $(if ($Profile -eq 'agent_windows') { 'windows-setup.json' } else { 'wsl-setup.json' })
$sourceMarker = if ($Profile -eq 'agent_windows') { 'windows\AgentWorkstation.Common.ps1' } else { 'windows\wsl_prepare.py' }
$owner = [Security.Principal.WindowsIdentity]::GetCurrent()
$setupLock = $null
$reportNativeSetup = $false
$webhookSelected = $PSBoundParameters.ContainsKey('ProtectedWebhook')
$notificationLevelSelected = $PSBoundParameters.ContainsKey('NotificationLevel')
$nativeToolSwitches = @('NodeVersions', 'GameDev', 'ShaderTools', 'Godot', 'MaterialMaker', 'Blender', 'Sunshine', 'AvTools',
                        'ImageMagick', 'RenderDoc', 'ObsStudio', 'Jq')
$nativeSelections = @('Node', 'Python', 'Go', 'T3CodeDesktop') + $nativeToolSwitches
$runnerHelpers = Join-Path $PSScriptRoot 'windows\GitHubRunner.Common.ps1'
if (Test-Path -LiteralPath $runnerHelpers) { . $runnerHelpers }
$bootstrapHelpers = Join-Path $PSScriptRoot 'windows\Bootstrap.Common.ps1'
if (Test-Path -LiteralPath $bootstrapHelpers) { . $bootstrapHelpers }

$wslStepNames = @{
    Packages = 'Updating installed Windows packages (winget upgrade --all)'
    Distribution = 'Updating WSL and preparing Ubuntu'
    Ubuntu = 'Applying the Basaltwater Ubuntu profile'
    Tools = 'Configuring Windows-side tools'
}

function Write-WindowsSetupBanner([string]$message) {
    Write-Host ('=' * 60)
    Write-Host $message
    Write-Host ('=' * 60)
}

function Save-State($value) {
    if (-not (Test-Path -LiteralPath $stateDirectory)) {
        New-Item -ItemType Directory -Path $stateDirectory | Out-Null
    }
    $temporary = Join-Path $stateDirectory ("state-" + [guid]::NewGuid() + ".json")
    $value | ConvertTo-Json -Depth 6 | Set-Content -LiteralPath $temporary -Encoding UTF8
    Move-Item -LiteralPath $temporary -Destination $statePath -Force
}

function Test-SourceFile([string]$path) {
    return [IO.File]::Exists('\\?\' + $path)
}

function Read-State {
    $saved = Get-Content -LiteralPath $statePath -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($saved.Version -ne 1 -or $saved.OwnerSid -ne $owner.User.Value -or
        $saved.Revision -notmatch '\A[0-9a-f]{40}\z' -or
        -not (Test-SourceFile (Join-Path $saved.Source $sourceMarker)) -or
        ($saved.PSObject.Properties['Profile'] -and $saved.Profile -ne $Profile)) {
        throw 'Saved setup state does not match this account, profile or source'
    }
    foreach ($option in $nativeToolSwitches) {
        if (-not $saved.PSObject.Properties[$option]) {
            $saved | Add-Member -NotePropertyName $option -NotePropertyValue $false
        }
    }
    if (-not $saved.PSObject.Properties['StorageRoot']) { $saved | Add-Member -NotePropertyName StorageRoot -NotePropertyValue '' }
    return $saved
}

function Invoke-Checked([string]$label, [scriptblock]$command) {
    & $command
    if ($LASTEXITCODE -ne 0) {
        throw "$label failed (exit code $LASTEXITCODE)"
    }
}

function Get-InstallerParameters([string]$source) {
    $tokens = $null; $errors = $null
    $installer = [Management.Automation.Language.Parser]::ParseFile(
        (Join-Path $source 'install.ps1'), [ref]$tokens, [ref]$errors)
    if ($errors.Count) { throw 'Selected source installer has invalid PowerShell syntax' }
    $installer.ParamBlock.Parameters | ForEach-Object { $_.Name.VariablePath.UserPath }
}

function Get-InstallerResumeOptions([string]$source) {
    $parameters = @(Get-InstallerParameters $source)
    $options = @{ Profile = $Profile; Resume = $true }
    # The parent already resolved a pinned revision. Re-entry must not fetch
    # main again or recurse; older installers did not update source by default.
    if ('NoUpdateSource' -in $parameters) { $options.NoUpdateSource = $true }
    if ($SkipWingetUpgrade) {
        if ('SkipWingetUpgrade' -notin $parameters) { throw 'Selected source does not support SkipWingetUpgrade; select a newer Basaltwater revision.' }
        $options.SkipWingetUpgrade = $true
    }
    if ($NoRestartT3) {
        if ('NoRestartT3' -notin $parameters) { throw 'Selected source does not support NoRestartT3; select a newer Basaltwater revision.' }
        $options.NoRestartT3 = $true
    }
    if ($NoReboot) {
        if ('NoReboot' -notin $parameters) { throw 'Selected source does not support NoReboot; select a newer Basaltwater revision.' }
        $options.NoReboot = $true
    }
    if ($Profile -eq 'server_wsl') {
        $options.CIRegisterWithGh = $CIRegisterWithGh
        $options.CIRegistrationTokenFile = $CIRegistrationTokenFile
        $options.CIPromptToken = $CIPromptToken
    }
    return $options
}

function Get-NativeToolSelection($saved = $null) {
    $selection = @{}
    foreach ($option in ($nativeToolSwitches + 'StorageRoot')) {
        if ($saved) { $selection[$option] = $saved.$option }
        else { $selection[$option] = Get-Variable -Name $option -Scope 1 -ValueOnly }
    }
    return [pscustomobject]$selection
}

function Get-NativeOptionalArguments($selection) {
    $arguments = @{}
    $supported = (Get-Command Invoke-NativeAgentSetup).Parameters
    foreach ($property in $selection.PSObject.Properties) {
        if ($property.Value) {
            $option = $property.Name
            if (-not $supported.ContainsKey($option)) { throw "Pinned source lacks $option; rerun the current installer to update Basaltwater." }
            $arguments[$option] = $selection.$option
        }
    }
    return $arguments
}

function Get-UnsupportedNativeOptions([string]$source, $selection) {
    $selected = ($nativeToolSwitches + 'StorageRoot') |
        Where-Object { $selection.PSObject.Properties[$_] -and $selection.$_ }
    if (-not $selected) { return }
    $parameters = @(Get-InstallerParameters $source)
    $selected | Where-Object { $_ -notin $parameters }
}

function Assert-NativeSourceOptions([string]$source, $selection) {
    $unsupported = @(Get-UnsupportedNativeOptions $source $selection)
    if ($unsupported.Count) {
        throw "Selected source does not support $($unsupported -join ', '). Select a newer Basaltwater revision."
    }
    if ($selection.StorageRoot) {
        . (Join-Path $source 'windows\DevelopmentStorage.Common.ps1')
        # Validate the entire layout before persisting source or storage changes.
        Set-NativeDevelopmentStorage $selection.StorageRoot -Plan 6>$null
    }
}

function Set-InstallerWebhookSelection([string]$source, $selection) {
    $links = if ($webhookSelected) { $ProtectedWebhook }
        elseif ($selection.PSObject.Properties['ProtectedWebhook']) { $selection.ProtectedWebhook }
    $multiple = $links -and $links.Contains(',')
    if (-not ($webhookSelected -or $notificationLevelSelected -or $multiple)) { return }
    $helper = Join-Path $source 'windows\Webhook.Common.ps1'
    if (-not (Test-Path -LiteralPath $helper -PathType Leaf)) {
        throw 'Selected source does not support Windows webhooks. Select a newer Basaltwater revision.'
    }
    if ($multiple -or $webhookSelected) {
        . $helper
        if ($multiple) {
            $reader = Get-Command Read-NativeWebhookTargets -CommandType Function -ErrorAction SilentlyContinue
            if (-not $reader -or $reader.ScriptBlock.File -ne $helper) {
                throw 'Selected source does not support multiple Windows webhooks. Select a newer Basaltwater revision.'
            }
        }
    }
    if ($webhookSelected) {
        if ($multiple) { $null = Read-NativeWebhookTargets $ProtectedWebhook }
        else { $null = Read-NativeWebhookTarget $ProtectedWebhook }
        $selection | Add-Member NoteProperty ProtectedWebhook $ProtectedWebhook -Force
    }
    if ($notificationLevelSelected) {
        $selection | Add-Member NoteProperty NotificationLevel $NotificationLevel.ToLowerInvariant() -Force
    }
}

function Complete-InstallerWebhookDelivery($selection, [string]$outcome) {
    try {
        Send-NativeSetupWebhook $selection $outcome
        Save-State $selection
    } catch {
        Write-Host '  [WARNING] Could not record the setup webhook result.'
    }
}

function Check-Host {
    $system = Get-CimInstance Win32_OperatingSystem
    if ($system.ProductType -ne 1 -or [int]$system.BuildNumber -lt 22000 -or
        $env:PROCESSOR_ARCHITECTURE -ne "AMD64") {
        throw "A fully updated x86-64 Windows 11 desktop installation is required"
    }
    $drive = Get-PSDrive -Name ([IO.Path]::GetPathRoot($stateDirectory).Substring(0, 1))
    $requiredSpace = if ($Profile -eq 'agent_windows') { 5GB } else { 15GB }
    if ($drive.Free -lt $requiredSpace) {
        throw "At least $($requiredSpace / 1GB) GiB of free space is required for the selected Windows setup"
    }
}

function Expand-SourceArchive([string]$archive, [string]$destination) {
    # PowerShell 5.1's Expand-Archive fails on long staging paths. Extended
    # Win32 paths let .NET copy entries without changing machine-wide policy.
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $destination = [IO.Path]::GetFullPath($destination).TrimEnd('\')
    $zip = [IO.Compression.ZipFile]::OpenRead($archive)
    try {
        foreach ($entry in $zip.Entries) {
            $relative = $entry.FullName.Replace('/', '\').TrimEnd('\')
            $parts = @($relative -split '\\')
            if (-not $relative -or $relative -match '[<>:"|?*\x00-\x1f]' -or
                @($parts | Where-Object { $_ -in @('', '.', '..') -or $_ -match '[. ]\z' -or
                    $_ -match '\A(?i:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\.|\z)' }).Count -or
                (($entry.ExternalAttributes -shr 16) -band 0xF000) -eq 0xA000) {
                throw "Unsafe source archive entry: $($entry.FullName)"
            }
            $target = '\\?\' + $destination + '\' + $relative
            if ($entry.FullName.EndsWith('/') -or $entry.FullName.EndsWith('\')) {
                [IO.Directory]::CreateDirectory($target) | Out-Null
                continue
            }
            [IO.Directory]::CreateDirectory($target.Substring(0, $target.LastIndexOf('\'))) | Out-Null
            $inputStream = $entry.Open()
            try {
                $outputStream = [IO.File]::Open($target, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write)
                try { $inputStream.CopyTo($outputStream) } finally { $outputStream.Dispose() }
            } finally { $inputStream.Dispose() }
        }
    } finally { $zip.Dispose() }
}

# Keep tokens in process memory. Keep this in sync with windows/GitHubApi.Common.ps1.
if (-not (Get-Variable -Name GitHubApiCredentialResolved -Scope Script -ErrorAction SilentlyContinue)) {
    $script:GitHubApiCredentialResolved = $false
    $script:GitHubApiCredential = $null
    $script:GitHubApiMissingWarned = $false
    $script:GitHubApiRejectedWarned = $false
}

function Get-GitHubApiHeaders([uri]$Uri) {
    if (-not ($Uri.IsAbsoluteUri -and $Uri.Scheme -eq 'https' -and
        $Uri.DnsSafeHost -eq 'api.github.com' -and $Uri.Port -eq 443 -and -not $Uri.UserInfo)) {
        return @{}
    }
    if (-not $script:GitHubApiCredentialResolved) {
        $script:GitHubApiCredentialResolved = $true
        foreach ($name in @('GH_TOKEN', 'GITHUB_TOKEN')) {
            $token = ([string][Environment]::GetEnvironmentVariable($name)).Trim()
            if ($token -cmatch '\A[!-~]{1,4096}\z') {
                $script:GitHubApiCredential = @{ Token = $token; Source = $name }
                break
            }
        }
        if (-not $script:GitHubApiCredential) {
            $gh = Get-Command gh.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
            if (-not $gh -and $env:ProgramFiles) {
                $gh = Get-Item (Join-Path $env:ProgramFiles 'GitHub CLI\gh.exe') -ErrorAction SilentlyContinue
            }
            if ($gh) {
                $info = New-Object Diagnostics.ProcessStartInfo
                $info.FileName = if ($gh -is [IO.FileInfo]) { $gh.FullName } else { $gh.Source }
                $info.Arguments = 'auth token --hostname github.com'
                $info.UseShellExecute = $false
                $info.CreateNoWindow = $true
                $info.RedirectStandardOutput = $true
                $info.RedirectStandardError = $true
                $info.EnvironmentVariables.Remove('GH_DEBUG')
                $info.EnvironmentVariables.Remove('GH_TOKEN')
                $info.EnvironmentVariables.Remove('GITHUB_TOKEN')
                $process = New-Object Diagnostics.Process
                $process.StartInfo = $info
                try {
                    if ($process.Start()) {
                        $output = $process.StandardOutput.ReadToEndAsync()
                        $errors = $process.StandardError.BaseStream.CopyToAsync([IO.Stream]::Null)
                        if (-not $process.WaitForExit(5000)) { $process.Kill() }
                        elseif ($process.ExitCode -eq 0) {
                            $token = $output.GetAwaiter().GetResult().Trim()
                            if ($token -cmatch '\A[!-~]{1,4096}\z') {
                                $script:GitHubApiCredential = @{ Token = $token; Source = "the current user's gh login" }
                            }
                        }
                    }
                } catch {
                    # An unavailable CLI is treated like a missing login.
                } finally { $process.Dispose() }
            }
        }
    }
    if ($script:GitHubApiCredential) {
        return @{ Authorization = 'Bearer ' + $script:GitHubApiCredential.Token }
    }
    if (-not $script:GitHubApiMissingWarned) {
        $script:GitHubApiMissingWarned = $true
        Write-Warning 'No GitHub credential found in GH_TOKEN, GITHUB_TOKEN or the current user''s gh login. Set GH_TOKEN or sign in with gh auth login --hostname github.com. Trying GitHub anonymously.'
    }
    return @{}
}

function Invoke-BasaltwaterGitHubApi([uri]$Uri, [int]$TimeoutSec = 30) {
    $headers = Get-GitHubApiHeaders $Uri
    for ($attempt = 0; $attempt -lt 2; $attempt++) {
        try {
            return Invoke-RestMethod -UseBasicParsing -TimeoutSec $TimeoutSec -Uri $Uri -Headers $headers -MaximumRedirection 0 -ErrorAction Stop
        } catch {
            $status = 0
            if ($_.Exception.PSObject.Properties['Response'] -and $_.Exception.Response) {
                $status = [int]$_.Exception.Response.StatusCode
            }
            if ($status -ne 401 -or -not $headers.ContainsKey('Authorization')) {
                if ($status) { throw "GitHub API request failed (HTTP $status)." }
                throw 'GitHub API request failed.'
            }
            if (-not $script:GitHubApiRejectedWarned) {
                $script:GitHubApiRejectedWarned = $true
                $source = $script:GitHubApiCredential.Source
                Write-Warning "GitHub rejected the credential from $source. Replace the token or renew the gh login. Trying GitHub anonymously."
            }
            $headers = @{}
        }
    }
}

function Resolve-Source([string]$reference) {
    if ($reference -notmatch '\A[A-Za-z0-9._-]+\z') {
        throw "Invalid release reference"
    }
    # Windows PowerShell 5.1 can spend more time reporting download progress
    # than transferring the archive. Keep this preference local to staging.
    $ProgressPreference = 'SilentlyContinue'
    $timer = [Diagnostics.Stopwatch]::StartNew()
    Write-Host "Resolving Basaltwater source ($reference)..."
    $commit = Invoke-BasaltwaterGitHubApi ("https://api.github.com/repos/bluehexagons/basaltwater/commits/" + $reference)
    $sha = [string]$commit.sha
    if ($sha -notmatch '\A[0-9a-f]{40}\z') {
        throw "Could not resolve a full source commit SHA"
    }
    if ($reference -match '\A[0-9a-f]{40}\z' -and $sha -ne $reference) {
        throw "Resolved source does not match the requested full commit"
    }
    Write-Host ('  Resolved {0} in {1:0.0}s.' -f $sha, $timer.Elapsed.TotalSeconds)
    New-Item -ItemType Directory -Path $stateDirectory -Force | Out-Null
    $root = Join-Path $stateDirectory ("source\" + $sha)
    if (-not (Test-SourceFile (Join-Path $root $sourceMarker)) -or
        -not (Test-SourceFile (Join-Path $root "install.ps1"))) {
        if (Test-Path -LiteralPath $root) { throw "Pinned source directory is incomplete: $root" }
        $archive = Join-Path $stateDirectory ("source-" + $sha + ".zip")
        $unpack = Join-Path $stateDirectory ("unpack-" + [guid]::NewGuid())
        New-Item -ItemType Directory -Path $unpack | Out-Null
        try {
            Write-Host 'Downloading Basaltwater source archive...'
            $timer.Restart()
            Invoke-WebRequest -UseBasicParsing -Uri ("https://github.com/bluehexagons/basaltwater/archive/" + $sha + ".zip") -OutFile $archive
            Write-Host ('  Downloaded source in {0:0.0}s.' -f $timer.Elapsed.TotalSeconds)
            Write-Host 'Extracting Basaltwater source archive...'
            $timer.Restart()
            Expand-SourceArchive $archive $unpack
            $children = @(Get-ChildItem -LiteralPath $unpack -Directory)
            if ($children.Count -ne 1 -or -not (Test-SourceFile (Join-Path $children[0].FullName $sourceMarker))) {
                throw "Downloaded source archive is incomplete"
            }
            New-Item -ItemType Directory -Path (Split-Path -Parent $root) -Force | Out-Null
            $unpackRoot = [IO.Path]::GetFullPath($unpack).TrimEnd('\') + '\'
            $sourceRoot = [IO.Path]::GetFullPath($stateDirectory).TrimEnd('\') + '\source\'
            if (-not $children[0].FullName.StartsWith($unpackRoot, [StringComparison]::OrdinalIgnoreCase) -or
                -not $root.StartsWith($sourceRoot, [StringComparison]::OrdinalIgnoreCase)) {
                throw 'Refusing to move source outside the staging/setup directories'
            }
            [IO.Directory]::Move('\\?\' + $children[0].FullName, '\\?\' + $root)
            Write-Host ('  Staged source in {0:0.0}s.' -f $timer.Elapsed.TotalSeconds)
        } finally {
            $unpackFull = [IO.Path]::GetFullPath($unpack)
            $stateRoot = [IO.Path]::GetFullPath($stateDirectory).TrimEnd('\') + '\'
            if (-not $unpackFull.StartsWith($stateRoot, [StringComparison]::OrdinalIgnoreCase)) {
                throw 'Refusing source cleanup outside the setup directory'
            }
            if ([IO.Directory]::Exists('\\?\' + $unpackFull)) { [IO.Directory]::Delete('\\?\' + $unpackFull, $true) }
            Remove-Item -LiteralPath $archive -Force -ErrorAction SilentlyContinue
        }
    } else { Write-Host 'Using the staged Basaltwater source.' }
    return @{ Revision = $sha; Source = $root }
}

function Ensure-Wsl {
    & wsl.exe --status 2>$null | Out-Null
    if ($LASTEXITCODE -eq 0) { return $true }
    Write-Host "Enabling WSL. Windows may require an administrator prompt."
    $process = Start-Process -FilePath "wsl.exe" -ArgumentList @("--install", "--no-distribution") -Verb RunAs -Wait -PassThru
    if ($process.ExitCode -ne 0 -and $process.ExitCode -ne 3010) {
        throw "WSL installation failed (exit code $($process.ExitCode))"
    }
    return $false
}

function Write-WslWindowsRestartInstructions([string]$Source) {
    $installer = (Join-Path $Source 'install.ps1').Replace("'", "''")
    Write-Host 'Restart Windows, log back into this account, then run in PowerShell.'
    Write-Host "powershell.exe -NoProfile -ExecutionPolicy Bypass -File '$installer' -Resume"
}

function Ensure-UbuntuPython {
    $pythonCheck = @('/usr/bin/python3', '-c', 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 2)')
    & wsl.exe --distribution $state.Distro --user root --exec @pythonCheck 2>$null | Out-Null
    if ($LASTEXITCODE -eq 0) { return }
    if ($LASTEXITCODE -eq 2) {
        throw "Ubuntu system Python 3.11 or newer is required; select a supported Ubuntu distro. Setup does not upgrade the Ubuntu release."
    }
    Invoke-Checked "Ubuntu Python prerequisite package index" {
        & wsl.exe --distribution $state.Distro --user root --exec /usr/bin/apt-get update -qq `
            '-o' 'APT::Update::Error-Mode=any'
    }
    Invoke-Checked "Ubuntu Python prerequisite" {
        & wsl.exe --distribution $state.Distro --user root --exec /usr/bin/env `
            DEBIAN_FRONTEND=noninteractive /usr/bin/apt-get install -y -qq --no-remove `
            '-o' 'DPkg::Lock::Timeout=300' '-o' 'Dpkg::Options::=--force-confdef' '-o' 'Dpkg::Options::=--force-confold' python3
    }
    Invoke-Checked "Ubuntu Python 3.11+ prerequisite verification" {
        & wsl.exe --distribution $state.Distro --user root --exec @pythonCheck
    }
}

function Select-Distro {
    if ($state.Distro) { return }
    $available = & wsl.exe --list --online
    if ($LASTEXITCODE -ne 0) { throw "Could not list official WSL distributions" }
    $catalog = ($available -join "`n") -replace [char]0, ''
    $names = @([regex]::Matches($catalog, '(?m)^\s*(Ubuntu-\d{2}\.\d{2})(?=\s|$)') |
        ForEach-Object { $_.Groups[1].Value } | Sort-Object -Unique -Descending)
    if (-not $names) { throw "No versioned stable Ubuntu distribution is available from WSL" }
    $state.Distro = $names[0]
    Save-State $state
}

function Ensure-Distro {
    $installed = (& wsl.exe --list --quiet | Out-String) -replace [char]0, ''
    if ($LASTEXITCODE -ne 0) { throw "Could not list installed WSL distributions" }
    if ($installed -match ("(?m)^" + [regex]::Escape($state.Distro) + "\s*$")) {
        if ($state.DistroSelection -ne 'explicit' -and -not $state.DistroOwned) {
            throw "Existing distro was not explicitly selected or confirmed created by setup. Rerun -Resume -DistroName $($state.Distro) to authorize reuse."
        }
        return
    }
    $online = (& wsl.exe --list --online | Out-String) -replace [char]0, ''
    if ($LASTEXITCODE -ne 0 -or $online -notmatch ("\b" + [regex]::Escape($state.Distro) + "\b")) {
        throw "Selected Ubuntu distribution is neither installed nor available online"
    }
    $arguments = @('--install', '--distribution', $state.Distro, '--no-launch')
    if ($state.DistroLocation) { $arguments += @('--location', $state.DistroLocation) }
    Invoke-Checked "Ubuntu installation" { & wsl.exe @arguments }
    $state.DistroOwned = $true
    Save-State $state
}

function Initialize-DistroSelection {
    # Old states cannot establish whether the user explicitly selected a distro.
    if (-not $state.PSObject.Properties['DistroSelection']) {
        $state | Add-Member -NotePropertyName DistroSelection -NotePropertyValue 'unknown'
    }
    if (-not $state.PSObject.Properties['DistroOwned']) {
        $state | Add-Member -NotePropertyName DistroOwned -NotePropertyValue $false
    }
    if (-not $state.PSObject.Properties['RestartRequired']) {
        $state | Add-Member -NotePropertyName RestartRequired -NotePropertyValue $false
    }
    if ($DistroName) {
        if ($state.Distro -and $state.Distro -ne $DistroName) {
            throw 'Resume -DistroName must match the saved distribution'
        }
        $state.Distro = $DistroName
        $state.DistroSelection = 'explicit'
    }
    Save-State $state
}

function Ensure-UbuntuConfiguration([string]$prepare) {
    $pendingRestart = $state.RestartRequired
    # Persist before Linux configuration: an interrupted run must still restart
    # even when the next configure invocation reports UNCHANGED.
    $state.RestartRequired = $true
    Save-State $state
    $changed = & wsl.exe --distribution $state.Distro --user root --exec /usr/bin/python3 $prepare configure --user $state.LinuxUser
    if ($LASTEXITCODE -ne 0) { throw "Ubuntu user/systemd preparation failed" }
    $pidOne = Get-UbuntuInitProcess $state.Distro
    if ($pendingRestart -or ($changed | Select-Object -Last 1) -eq 'CHANGED' -or
        $pidOne -ne 'systemd') {
        Invoke-Checked "WSL distribution restart" { & wsl.exe --terminate $state.Distro }
        if ((Get-UbuntuInitProcess $state.Distro) -ne 'systemd') {
            throw 'Ubuntu did not start with systemd after the distro restart. Check /etc/wsl.conf and WSL, then rerun the saved installer with -Resume.'
        }
    }
    $state.RestartRequired = $false
    Save-State $state
}

function Wsl-Path([string]$windowsPath) {
    $path = & wsl.exe --distribution $state.Distro --user root --exec wslpath -u $windowsPath
    if ($LASTEXITCODE -ne 0 -or -not $path) { throw "Could not translate a Windows source path for WSL" }
    return ($path | Select-Object -Last 1).Trim()
}

function Ensure-WorkerTask {
    if (-not $state.BuildServer) { return }
    $taskName = "Basaltwater WSL worker"
    $taskScript = Join-Path $state.Source "windows\Start-WslWorker.ps1"
    $arguments = '-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File "' +
        $taskScript + '" -Distribution "' + $state.Distro + '"'
    $userName = $owner.Name
    $action = New-ScheduledTaskAction -Execute "powershell.exe" -Argument $arguments
    $trigger = New-ScheduledTaskTrigger -AtLogOn -User $userName
    $principal = New-ScheduledTaskPrincipal -UserId $userName -LogonType Interactive -RunLevel Limited
    $settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit (New-TimeSpan -Seconds 0)
    Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Force | Out-Null
    Start-ScheduledTask -TaskName $taskName
}

try {
    Check-Host
    if ($Profile -ne 'agent_windows' -and ($webhookSelected -or $notificationLevelSelected)) {
        throw 'Windows webhook options require the agent_windows profile.'
    }
    if ($UpdateSource -and $NoUpdateSource) { throw 'Choose UpdateSource or NoUpdateSource, not both' }
    if ($NoUpdateSource -and $Version) { throw 'Version cannot be combined with NoUpdateSource' }
    if ($Profile -eq 'agent_windows' -and (Test-Path -LiteralPath $statePath)) { $Resume = $true }
    if ($UpdateSource -and -not $Resume) { throw 'UpdateSource requires Resume when no native installation exists' }
    $updateSourceSelected = $UpdateSource -or ($Profile -eq 'agent_windows' -and -not $NoUpdateSource)
    if ($Profile -eq 'agent_windows') {
        foreach ($option in @('BuildServer', 'LinuxUser', 'DistroName', 'DistroLocation',
                              'CIRepository', 'CIOrganization', 'CIAllowedUser', 'CILabel',
                              'CIRunnerGroup', 'CIRegisterWithGh', 'CIRegistrationTokenFile', 'CIPromptToken')) {
            if ($PSBoundParameters.ContainsKey($option)) { throw "$option is not available with agent_windows" }
        }
        if (-not $PSBoundParameters.ContainsKey('T3CodeDesktop')) { $T3CodeDesktop = $true }
        $storageSelected = $PSBoundParameters.ContainsKey('StorageRoot') -or [bool]$StorageDrive
        if ($StorageDrive) {
            if ($StorageDrive -notmatch '\A[A-Za-z]:?\z') { throw 'StorageDrive must be one drive letter, such as F or F:' }
            if ($PSBoundParameters.ContainsKey('StorageRoot')) { throw 'Choose StorageDrive or StorageRoot, not both' }
            $StorageRoot = $StorageDrive.Substring(0, 1).ToUpperInvariant() + ':\Basaltwater'
        }
        if ($PSBoundParameters.ContainsKey('StorageRoot') -and [string]::IsNullOrWhiteSpace($StorageRoot)) {
            throw 'StorageRoot cannot be empty; omit it to retain saved storage or select a directory.'
        }
    } else {
        foreach ($option in ($nativeToolSwitches + @('StorageRoot', 'StorageDrive', 'NoReboot', 'SkipWingetUpgrade'))) {
            if ($PSBoundParameters.ContainsKey($option)) { throw "$option requires agent_windows" }
        }
    }
    if ($LinuxUser -and ($LinuxUser -notmatch '^[a-z_][a-z0-9_-]{0,31}$' -or $LinuxUser -eq "root")) {
        throw "Invalid Ubuntu username"
    }
    if ($DistroName -and $DistroName -notmatch '^Ubuntu(?:-[0-9]{2}\.[0-9]{2})?$') {
        throw "Distribution name must be an official stable Ubuntu WSL name"
    }
    if ($DistroLocation -and $DistroLocation -notmatch '^[A-Za-z]:[\\/]') {
        throw "Distribution location must be an absolute Windows drive path"
    }
    if ($Version -and $Version -notmatch '\A[A-Za-z0-9._-]+\z') { throw "Invalid release reference" }
    # Both supported Windows channels track main; Version selects an explicit ref.
    $sourceReference = if ($Version) { $Version } else { 'main' }
    $runnerConfig = $null
    if ($CIRepository.Count -or $CIOrganization) {
        # The download-only entry point has no companion files. The pinned
        # installer validates the saved options before any Windows/WSL changes.
        if (Get-Command Assert-RunnerArguments -ErrorAction SilentlyContinue) {
            Assert-RunnerArguments $CIRepository $CIOrganization $CIAllowedUser $CILabel $CIRunnerGroup `
                $CIRegisterWithGh $CIRegistrationTokenFile $CIPromptToken
        }
        $runnerConfig = [pscustomobject]@{ Repository = @($CIRepository); Organization = $CIOrganization;
            AllowedUser = @($CIAllowedUser); Label = @($CILabel); RunnerGroup = $CIRunnerGroup }
    } elseif (($CIAllowedUser.Count -or $CIRegisterWithGh -or $CIRegistrationTokenFile -or $CIPromptToken) -and -not $Resume) {
        throw 'CI options require CIRepository or CIOrganization'
    }
    # Use the existing saved list across installer versions and PowerShell handoffs.
    $agentTools = @(
        if ($Codex) { 'codex' }
        if ($Claude) { 'claude' }
        if ($OpenCode) { 'opencode' }
        if ($Antigravity) { 'antigravity' }
    )
    foreach ($selection in $AgentTool) {
        foreach ($tool in $selection.Split(',') | ForEach-Object { $_.Trim().ToLowerInvariant() }) {
            if ($tool -notin @('gh', 'codex', 'claude', 'opencode', 'antigravity')) {
                throw "Unsupported agent tool: $tool"
            }
            $agentTools += $tool
        }
    }
    $toolsRequested = $agentTools.Count -gt 0
    if ($Profile -eq 'agent_windows') {
        $agentTools = @('gh') + $agentTools
        if (-not $Resume -and -not @($agentTools | Where-Object { $_ -in @('codex', 'claude', 'opencode', 'antigravity') }).Count) {
            throw 'Select -Codex, -Claude, -OpenCode or -Antigravity. The legacy form requires -AgentTool followed by a provider name.'
        }
    }
    $agentTools = @($agentTools | Select-Object -Unique)
    if ($Plan) {
        if ($Resume -and -not (Test-Path -LiteralPath $statePath)) {
            throw "No saved $Profile setup is available to resume"
        }
        Write-WindowsSetupBanner 'DRY-RUN MODE ENABLED (-Plan)'
        Write-Host "Profile: $Profile"
        if ($NoRestartT3) { Write-Host 'T3 Code restart: disabled for this run.' }
        if ($updateSourceSelected) { Write-Host 'Source: resolve the selected revision during setup. This plan uses local source when available.' }
        if ($Profile -eq 'agent_windows') {
            Write-Host 'PowerShell: install stable PowerShell 7 if needed.'
            if ($NoReboot) { Write-Host 'Windows restart: report only.' }
            else { Write-Host 'Windows restart: restart when required and resume interrupted setup at the next login.' }
            $planSource = $PSScriptRoot
            $preview = [pscustomobject]@{}
            if ($Resume) {
                $preview = Read-State
                $planSource = $preview.Source
                if ($toolsRequested) {
                    $agentTools = @(@($preview.AgentTool) + $agentTools | Select-Object -Unique)
                } else { $agentTools = @($preview.AgentTool) }
                foreach ($option in $nativeSelections) {
                    if (-not $PSBoundParameters.ContainsKey($option)) { Set-Variable -Name $option -Value $preview.$option }
                }
                if (-not $storageSelected) { $StorageRoot = $preview.StorageRoot }
                # A plan cannot fetch newer helpers. Prefer the checkout or
                # show the download-only summary when the saved source is older.
                if ($updateSourceSelected -and $planSource -ne $PSScriptRoot) {
                    $unsupported = @(Get-UnsupportedNativeOptions $planSource (Get-NativeToolSelection))
                    if ($SkipWingetUpgrade -and 'SkipWingetUpgrade' -notin @(Get-InstallerParameters $planSource)) {
                        $unsupported += 'SkipWingetUpgrade'
                    }
                    if ($unsupported.Count -or ($Version -and (Test-Path -LiteralPath (Join-Path $PSScriptRoot $sourceMarker)))) {
                        $planSource = $PSScriptRoot
                        Write-Host 'Preview uses the current installer. Setup will check the requested revision before saving changes.'
                    }
                }
            }
            if ($webhookSelected -or $notificationLevelSelected) {
                $webhookSource = $planSource
                if ($updateSourceSelected -and (Test-Path -LiteralPath (Join-Path $PSScriptRoot 'windows\Webhook.Common.ps1'))) {
                    $webhookSource = $PSScriptRoot
                }
                if (Test-Path -LiteralPath (Join-Path $webhookSource 'windows\Webhook.Common.ps1')) {
                    Set-InstallerWebhookSelection $webhookSource $preview
                } elseif (-not $updateSourceSelected) {
                    throw 'Selected source does not support Windows webhooks. Select a newer Basaltwater revision.'
                } else { Write-Host '  Webhook settings will be checked against the selected source before setup.' }
            }
            if ($webhookSelected -or ($preview.PSObject.Properties['ProtectedWebhook'] -and $preview.ProtectedWebhook) -or
                $notificationLevelSelected) {
                $level = if ($notificationLevelSelected) { $NotificationLevel }
                    elseif ($preview.PSObject.Properties['NotificationLevel']) { $preview.NotificationLevel } else { 'normal' }
                $configured = $webhookSelected -or ($preview.PSObject.Properties['ProtectedWebhook'] -and $preview.ProtectedWebhook)
                $count = if ($webhookSelected) { $ProtectedWebhook.Split(',').Count }
                    elseif ($configured) { $preview.ProtectedWebhook.Split(',').Count } else { 0 }
                Write-Host "  Setup webhook configured: $configured ($count destinations, notification level: $level)."
            }
            $nativeHelpers = Join-Path $planSource 'windows\AgentWorkstation.Common.ps1'
            if (Test-Path -LiteralPath $nativeHelpers) {
                . $nativeHelpers
                $nativeOptions = Get-NativeOptionalArguments (Get-NativeToolSelection)
                if ($SkipWingetUpgrade) {
                    if (-not (Get-Command Invoke-NativeAgentSetup).Parameters.ContainsKey('SkipWingetUpgrade')) {
                        throw 'Selected source does not support SkipWingetUpgrade; select a newer Basaltwater revision.'
                    }
                    $nativeOptions.SkipWingetUpgrade = $true
                }
                Invoke-NativeAgentSetup -Source $planSource -AgentTool $agentTools -Node:$Node `
                    -Python:$Python -Go:$Go -T3CodeDesktop:$T3CodeDesktop -Plan @nativeOptions
            } else {
                Write-Host "Agent tools: $($agentTools -join ', ')"
                if ($StorageRoot) { Write-Host "Development storage: $StorageRoot (mounted NTFS directory)" }
                Write-Host "`nSetup plan:"
                if ($SkipWingetUpgrade) { Write-Host '  01. Check WinGet (skip bulk package upgrade)' }
                else { Write-Host '  01. Update installed Windows packages (winget upgrade --all)' }
                Write-Host '  02. Configure Git, Git Bash and GitHub CLI'
                Write-Host '  03. Install selected agents and development tools'
                $nodeSelected = $Node -or 'codex' -in $agentTools -or 'opencode' -in $agentTools
                Write-Host "      Runtimes: Node.js: $nodeSelected, Python: $($Python -or $GameDev), Go: $($Go -or $GameDev), Node versions: $($NodeVersions -or $GameDev)"
                Write-Host "      Optional tools: Game dev: $([bool]$GameDev), Shader tools: $([bool]$ShaderTools), Godot: $([bool]$Godot), Material Maker: $([bool]$MaterialMaker), Blender: $([bool]$Blender)"
                Write-Host "      Utilities: ImageMagick: $([bool]$ImageMagick), RenderDoc: $([bool]$RenderDoc), OBS Studio: $([bool]$ObsStudio), jq: $([bool]$Jq)"
                Write-Host "      Desktop: AV tools: $([bool]$AvTools), Sunshine: $([bool]$Sunshine), T3 Code: $([bool]$T3CodeDesktop)"
                Write-Host '  04. Install managed skills, basaltw and shell integration'
            }
            Write-Host "`n[DRY-RUN] No setup steps were applied."
            return
        }
        $hasRunner = [bool]$runnerConfig
        if ($Resume) {
            $preview = Read-State
            $LinuxUser = $preview.LinuxUser
            if ($DistroName -and $preview.Distro -and $DistroName -ne $preview.Distro) {
                throw 'Resume -DistroName must match the saved distribution'
            }
            if (-not $DistroName) { $DistroName = $preview.Distro }
            $Node = $preview.Node
            $Python = $preview.Python
            $Go = $preview.Go
            if ($toolsRequested) {
                $agentTools = @(@($preview.AgentTool) + $agentTools | Select-Object -Unique)
            } else { $agentTools = @($preview.AgentTool) }
            $BuildServer = $preview.BuildServer
            $T3CodeDesktop = $preview.T3CodeDesktop
            if ($preview.PSObject.Properties['GitHubRunner'] -and $preview.GitHubRunner) { $hasRunner = $true }
        }
        if ($LinuxUser) { Write-Host "Linux user: $LinuxUser" }
        if ($DistroName) { Write-Host "Distribution: $DistroName" }
        $runtimes = @(
            if ($Node) { 'Node.js' }
            if ($Python) { 'Python' }
            if ($Go) { 'Go' }
        )
        if ($runtimes.Count) { Write-Host "Ubuntu runtimes: $($runtimes -join ', ')" }
        if ($agentTools.Count) { Write-Host "Agent tools: $($agentTools -join ', ')" }
        Write-Host 'Prerequisite: enable WSL if needed, then restart Windows and resume setup.'
        Write-Host "`nSetup plan:"
        Write-Host "  01. $($wslStepNames.Packages)"
        Write-Host "  02. $($wslStepNames.Distribution)"
        Write-Host "  03. $($wslStepNames.Ubuntu)"
        Write-Host '      Refresh selected tools and prune obsolete APT downloads.'
        if ($BuildServer -or $T3CodeDesktop) {
            Write-Host "  04. $($wslStepNames.Tools)"
            if ($BuildServer) { Write-Host '      WSL build worker at Windows login' }
            if ($T3CodeDesktop) { Write-Host '      T3 Code desktop' }
        }
        if ($hasRunner) { Write-Host 'After the numbered phases: configure the GitHub Actions runner.' }
        Write-Host "`n[DRY-RUN] No setup steps were applied."
        return
    }
    New-Item -ItemType Directory -Path $stateDirectory -Force | Out-Null
    try {
        $setupLock = [IO.File]::Open((Join-Path $stateDirectory 'setup.lock'),
            [IO.FileMode]::OpenOrCreate, [IO.FileAccess]::ReadWrite, [IO.FileShare]::None)
    } catch [IO.IOException] { throw 'Another Windows setup is already running; wait for it to finish.' }
    if (Test-Path -LiteralPath $statePath) {
        if (-not $Resume) { throw "An installation already exists. Rerun the saved installer with -Resume." }
        $state = Read-State
    } elseif ($Resume) {
        throw "No saved $Profile setup is available to resume"
    } else {
        if ($Profile -eq 'server_wsl') {
            if (-not $LinuxUser) { $LinuxUser = $env:USERNAME.ToLowerInvariant() }
            if ($LinuxUser -notmatch '^[a-z_][a-z0-9_-]{0,31}$' -or $LinuxUser -eq "root") {
                $LinuxUser = Read-Host "Choose a lowercase Ubuntu username"
            }
            if ($LinuxUser -notmatch '^[a-z_][a-z0-9_-]{0,31}$' -or $LinuxUser -eq "root") {
                throw "Invalid Ubuntu username"
            }
        }
        $resolved = Resolve-Source $sourceReference
        $resumeOptions = Get-InstallerResumeOptions $resolved.Source
        if ($Profile -eq 'agent_windows') {
            Assert-NativeSourceOptions $resolved.Source (Get-NativeToolSelection)
        }
        $state = [pscustomobject]@{
            Version = 1
            Profile = $Profile
            OwnerSid = $owner.User.Value
            Revision = $resolved.Revision
            Source = $resolved.Source
            Distro = $DistroName
            DistroSelection = $(if ($DistroName) { 'explicit' } else { 'automatic' })
            DistroOwned = $false
            RestartRequired = $false
            DistroLocation = $DistroLocation
            LinuxUser = $LinuxUser
            BuildServer = [bool]$BuildServer
            T3CodeDesktop = [bool]$T3CodeDesktop
            Node = [bool]$Node
            Python = [bool]$Python
            Go = [bool]$Go
            StorageRoot = $StorageRoot
            AgentTool = $agentTools
            GitHubRunner = $runnerConfig
            Phase = "staged"
        }
        foreach ($option in $nativeToolSwitches) {
            $state | Add-Member -NotePropertyName $option -NotePropertyValue ([bool](Get-Variable -Name $option -ValueOnly))
        }
        if ($Profile -eq 'agent_windows') { Set-InstallerWebhookSelection $resolved.Source $state }
        Save-State $state
        $stagedInstaller = Join-Path $state.Source "install.ps1"
        $setupLock.Dispose()
        $setupLock = $null
        & $stagedInstaller @resumeOptions
        if (-not $?) { throw "Staged setup failed; rerun the saved installer with -Profile $Profile -Resume" }
        return
    }

    if ($Profile -eq 'server_wsl') { Initialize-DistroSelection }
    if (-not $state.PSObject.Properties['GitHubRunner']) {
        $state | Add-Member -NotePropertyName GitHubRunner -NotePropertyValue $null
    }
    if ($runnerConfig) { $state.GitHubRunner = $runnerConfig; Save-State $state }
    if ($Profile -eq 'agent_windows') {
        foreach ($option in $nativeSelections) {
            if ($PSBoundParameters.ContainsKey($option)) { $state.$option = [bool](Get-Variable -Name $option -ValueOnly) }
        }
        if ($storageSelected) { $state.StorageRoot = $StorageRoot }
    }
    if ($toolsRequested) {
        $state.AgentTool = @(@($state.AgentTool) + $agentTools | Select-Object -Unique)
    }
    $resolved = @{ Revision = $state.Revision; Source = $state.Source }
    if ($updateSourceSelected) {
        $resolved = Resolve-Source $sourceReference
    }
    if ($Profile -eq 'agent_windows') {
        Assert-NativeSourceOptions $resolved.Source $state
        Set-InstallerWebhookSelection $resolved.Source $state
        $state.PSObject.Properties.Remove('WebhookDelivery')
    }
    $resumeOptions = Get-InstallerResumeOptions $resolved.Source
    # A pasted download has no companion helpers. Always enter the selected
    # source directory, even when its revision is unchanged or updates are off.
    $inSelectedSource = [string]::Equals([IO.Path]::GetFullPath($PSScriptRoot).TrimEnd('\'),
        [IO.Path]::GetFullPath($resolved.Source).TrimEnd('\'), [StringComparison]::OrdinalIgnoreCase)
    if ($state.Revision -ne $resolved.Revision -or $state.Source -ne $resolved.Source -or -not $inSelectedSource) {
        $state.Revision = $resolved.Revision
        $state.Source = $resolved.Source
        $state.Phase = 'staged'
        Save-State $state
        $setupLock.Dispose()
        $setupLock = $null
        & (Join-Path $state.Source 'install.ps1') @resumeOptions
        if (-not $?) { throw 'Pinned source setup failed; rerun the installer to retry' }
        return
    }
    if ($Profile -eq 'agent_windows') {
        $completionOptions = @{}
        if ($NoRestartT3) { $completionOptions.NoRestartT3 = $true }
        . (Join-Path $state.Source 'windows\AgentWorkstation.Common.ps1')
        . (Join-Path $state.Source 'windows\T3Completion.Common.ps1')
        . (Join-Path $state.Source 'windows\WindowsRestart.Common.ps1')
        . (Join-Path $state.Source 'windows\PowerShell.Common.ps1')
        . (Join-Path $state.Source 'windows\Development.Common.ps1')
        Assert-NativeDevelopmentIdle
        Clear-NativeWindowsRestart
        $nativeOptions = Get-NativeOptionalArguments (Get-NativeToolSelection $state)
        if ($SkipWingetUpgrade) { $nativeOptions.SkipWingetUpgrade = $true }
        $state.Phase = 'applying'
        Save-State $state
        if (-not (Test-NativePowerShell7Host)) {
            Write-Host 'Preparing PowerShell 7 for native Windows setup...'
            $shell = Ensure-NativePowerShell7
            Write-Host 'Continuing native Windows setup in PowerShell 7.'
            $handoff = Get-InstallerResumeOptions $state.Source
            $setupLock.Dispose(); $setupLock = $null
            Invoke-NativePowerShell7Installer -Shell $shell -Installer (Join-Path $state.Source 'install.ps1') -Options $handoff
            return
        }
        Write-WindowsSetupBanner "Native Windows Setup ($Profile)"
        Write-Host "User: $($owner.Name)"
        if ($state.PSObject.Properties['ProtectedWebhook'] -and $state.ProtectedWebhook) {
            . (Join-Path $state.Source 'windows\Webhook.Common.ps1')
            $reportNativeSetup = $true
        }
        Invoke-NativeAgentSetup -Source $state.Source -AgentTool @($state.AgentTool) -Node:$state.Node `
            -Python:$state.Python -Go:$state.Go -T3CodeDesktop:$state.T3CodeDesktop @nativeOptions
        $state.Phase = 'complete'
        Save-State $state
        Write-Host "`nFinalizing Windows setup..."
        # Completion can restart T3 or Windows, so finish housekeeping first.
        . (Join-Path $state.Source 'windows\SourceRetention.Common.ps1')
        Invoke-NativeSourceRetention $stateDirectory
        Invoke-NativeSetupCompletion -Source $state.Source -T3CodeDesktop:$state.T3CodeDesktop `
            -SetupState $state -NoReboot:$NoReboot @completionOptions
        if ($reportNativeSetup) { Complete-InstallerWebhookDelivery $state complete }
        Write-Host ''
        Write-WindowsSetupBanner '[OK] Basaltwater native Windows coding setup complete.'
        Write-Host '  Open a new terminal and run basaltw doctor. Authenticate each selected provider.'
        Write-Host '  Configure your Git name and email if needed.'
        if ($state.T3CodeDesktop) { Write-Host '  Select the local Windows connection in T3 Code.' }
        return
    }
    . (Join-Path $PSScriptRoot 'windows\SetupOutput.Common.ps1')
    Write-WindowsSetupBanner "Ubuntu WSL Setup ($Profile)"
    Write-Host "Linux user: $($state.LinuxUser)"
    if ($state.GitHubRunner) {
        $ci = $state.GitHubRunner
        Assert-RunnerArguments @($ci.Repository) $ci.Organization @($ci.AllowedUser) @($ci.Label) $ci.RunnerGroup `
            $CIRegisterWithGh $CIRegistrationTokenFile $CIPromptToken
    }
    Write-Host "`nChecking Windows Subsystem for Linux..."
    if (-not (Ensure-Wsl)) {
        $state.Phase = "restart-required"
        Save-State $state
        Write-Host '  [RESTART REQUIRED] Finish enabling WSL before continuing setup.'
        Write-WslWindowsRestartInstructions $state.Source
        return
    }
    Write-Host '  [OK] WSL is enabled.'
    $state.Phase = 'applying'
    Save-State $state
    $wslSteps = [ordered]@{
        $wslStepNames.Packages = {
            Ensure-Winget
            Update-WingetPackages
        }
        $wslStepNames.Distribution = {
            Invoke-Checked "WSL update" { & wsl.exe --update }
            Select-Distro
            Write-Host "  Distribution: $($state.Distro)"
            Ensure-Distro
            $osRelease = & wsl.exe --distribution $state.Distro --user root --exec /usr/bin/cat /etc/os-release
            if ($LASTEXITCODE -ne 0 -or -not @($osRelease | Where-Object { $_ -match '^ID="?ubuntu"?\s*$' })) {
                throw "Selected WSL distribution is not Ubuntu"
            }
            Invoke-Checked "WSL 2 selection" { & wsl.exe --set-version $state.Distro 2 }
            Ensure-UbuntuPython
            $prepare = Wsl-Path (Join-Path $state.Source "windows\wsl_prepare.py")
            $sourcePath = Wsl-Path $state.Source
            Ensure-UbuntuConfiguration $prepare
            Invoke-Checked "source staging" {
                & wsl.exe --distribution $state.Distro --user root --exec /usr/bin/python3 $prepare stage --source $sourcePath --revision $state.Revision
            }
        }
        $wslStepNames.Ubuntu = {
            $linuxSource = "/opt/basaltwater/releases/" + $state.Revision
            $setupArgs = @(Get-UbuntuSetupArguments $state)
            Invoke-Checked "Ubuntu WSL setup" {
                & wsl.exe --distribution $state.Distro --user root --exec /usr/bin/python3 ($linuxSource + "/remote_setup.py") @setupArgs
            }
        }
    }
    if ($state.BuildServer -or $state.T3CodeDesktop) {
        $wslSteps[$wslStepNames.Tools] = {
            if ($state.BuildServer) { Ensure-WingetPackage 'Git.Git' 'Git for Windows installation' }
            if ($state.T3CodeDesktop) { Ensure-WingetPackage 'T3Tools.T3Code' 'T3 Code desktop installation' }
            Ensure-WorkerTask
        }
    }
    Invoke-WindowsSetupSteps $wslSteps
    $state.Phase = "complete"
    Save-State $state
    if ($state.GitHubRunner) {
        Write-Host "`nConfiguring the GitHub Actions runner..."
        try {
            Ensure-WingetPackage 'Git.Git' 'Git for Windows installation'
            Ensure-WingetPackage 'Microsoft.PowerShell' 'PowerShell installation'
            if ($CIRegisterWithGh) { Ensure-WingetPackage 'GitHub.cli' 'GitHub CLI installation' }
            $runnerOptions = @{
                Repository = @($state.GitHubRunner.Repository); Organization = $state.GitHubRunner.Organization
                AllowedUser = @($state.GitHubRunner.AllowedUser); Label = @($state.GitHubRunner.Label)
                RunnerGroup = $state.GitHubRunner.RunnerGroup; RegisterWithGh = $CIRegisterWithGh
                RegistrationTokenFile = $CIRegistrationTokenFile; PromptToken = $CIPromptToken
            }
            & (Join-Path $state.Source 'windows\Setup-GitHubRunner.ps1') @runnerOptions
        } catch {
            Write-Warning ('GitHub runner setup remains incomplete. Other setup completed; retry windows\Setup-GitHubRunner.ps1. ' + $_.Exception.Message)
        }
    }
    Write-Host "`nFinalizing Windows setup..."
    . (Join-Path $state.Source 'windows\AgentWorkstation.Common.ps1')
    . (Join-Path $state.Source 'windows\T3Completion.Common.ps1')
    . (Join-Path $state.Source 'windows\SourceRetention.Common.ps1')
    Invoke-NativeSourceRetention $stateDirectory
    Invoke-NativeSetupCompletion -Source $state.Source -T3CodeDesktop:$state.T3CodeDesktop -NoRestartT3:$NoRestartT3
    Write-Host ''
    Write-WindowsSetupBanner '[OK] Basaltwater Ubuntu WSL setup complete.'
    Write-Host "  Authenticate selected agents in Ubuntu as $($state.LinuxUser)."
    if ($state.T3CodeDesktop) {
        Write-Host "On an unmanaged Windows machine, select $($state.Distro) in T3 Code Settings > Sharing & access (Connections in older clients)."
        Write-Host 'Windows managed policy disables desktop WSL environments. If unavailable, preserve policy and ask the administrator to review the intended environment.'
    }
} catch {
    $setupError = $_
    if ($reportNativeSetup) {
        $outcome = if ($setupError.Exception.Data['Basaltwater.WindowsRestartRequired']) { 'restart-required' } else { 'failed' }
        Complete-InstallerWebhookDelivery $state $outcome
    }
    if ($setupLock -and $setupError.Exception.Data['Basaltwater.WindowsRestartRequired']) {
        $state.Phase = 'restart-required'
        Save-State $state
        if ($Profile -eq 'agent_windows') {
            $installerReason = [string]$setupError.Exception.Data['Basaltwater.WindowsRestartReason']
            $recoveryOptions = @{}
            if ($SkipWingetUpgrade) { $recoveryOptions.SkipWingetUpgrade = $true }
            if (Invoke-NativeWindowsRestart -State $state -Required -InstallerReason $installerReason `
                    -NoReboot:$NoReboot -NoRestartT3:$NoRestartT3 @recoveryOptions) { return }
        } else {
            Write-WslWindowsRestartInstructions $state.Source
        }
    }
    Write-Error $setupError
    exit 1
} finally {
    if ($setupLock) { $setupLock.Dispose() }
}

<# Offline downloaded-installer entry tests; child setup operations are fixtures. #>
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
function Assert-True([bool]$Condition, [string]$Message) { if (-not $Condition) { throw $Message } }
$repo = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$temporary = Join-Path ([IO.Path]::GetTempPath()) ('basaltwater-entry-' + [guid]::NewGuid().ToString('N'))
$savedLocal = $env:LOCALAPPDATA; $savedCapture = $env:BASALTWATER_TEST_CAPTURE
New-Item -ItemType Directory -Path $temporary | Out-Null
try {
    $env:LOCALAPPDATA = $temporary
    $env:BASALTWATER_TEST_CAPTURE = Join-Path $temporary 'parameters.json'
    $text = Get-Content -LiteralPath (Join-Path $repo 'install.ps1') -Raw
    $tokens = $null; $errors = $null
    $ast = [Management.Automation.Language.Parser]::ParseInput($text, [ref]$tokens, [ref]$errors)
    $relay = $ast.Find({ param($node)
        $node -is [Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq 'Invoke-InstallerScriptBlock'
    }, $true)
    Invoke-Expression $relay.Extent.Text
    # Use a real child PowerShell with flags, false switches, arrays, Unicode,
    # punctuation and a trailing backslash, without native argv string quoting.
    $fixture = @'
[CmdletBinding()]
param([switch]$Sunshine, [switch]$T3CodeDesktop, [string[]]$AgentTool, [string]$StorageRoot)
@{ Options = $PSBoundParameters; Path = $PSCommandPath } | ConvertTo-Json -Depth 4 |
    Set-Content -LiteralPath $env:BASALTWATER_TEST_CAPTURE -Encoding UTF8
[Console]::Error.WriteLine('fixture warning')
'@
    $root = 'F:\cache & ' + [char]0x03bb + "'s\"
    Invoke-InstallerScriptBlock $fixture @{ Sunshine = [switch]$true; T3CodeDesktop = [switch]$false;
        AgentTool = @('claude', 'opencode'); StorageRoot = $root }
    $received = Get-Content -LiteralPath $env:BASALTWATER_TEST_CAPTURE -Raw | ConvertFrom-Json
    Assert-True ($received.Options.Sunshine.IsPresent -and -not $received.Options.T3CodeDesktop.IsPresent -and
        ($received.Options.AgentTool -join ',') -eq 'claude,opencode' -and $received.Options.StorageRoot -eq $root) 'Downloaded installer lost typed options'
    Assert-True (-not (Test-Path -LiteralPath $received.Path)) 'Installer relay retained its temporary script'
    $failed = $false
    try { Invoke-InstallerScriptBlock ($fixture + "`nexit 19") @{} } catch { $failed = $true }
    Assert-True $failed 'Downloaded installer hid a child failure'
    $received = Get-Content -LiteralPath $env:BASALTWATER_TEST_CAPTURE -Raw | ConvertFrom-Json
    Assert-True (-not (Test-Path -LiteralPath $received.Path)) 'Failed relay retained its temporary script'

    # Exercise the actual pasted scriptblock and root parameter binder. Only
    # host observations are stubbed; Plan must exit before downloads or setup.
    $safe = $text.Replace('$ErrorActionPreference = "Stop"', @'
$ErrorActionPreference = 'Stop'
function Get-CimInstance { return [pscustomobject]@{ ProductType = 1; BuildNumber = 26100 } }
function Get-PSDrive { return [pscustomobject]@{ Free = 100GB } }
function Invoke-RestMethod { throw 'Plan tried to download source' }
function Invoke-WebRequest { throw 'Plan tried to download source' }
'@)
    $plan = & ([scriptblock]::Create($safe)) -Profile agent_windows -Codex -GameDev -ShaderTools -Godot -Sunshine -ImageMagick -RenderDoc -ObsStudio -Jq -StorageDrive F: -Plan 6>&1 | Out-String
    Assert-True ($plan -match 'ImageMagick: True, RenderDoc: True, OBS Studio: True, jq: True') 'Pasted preview omitted selected utilities'
    Assert-True ($plan -match 'Sunshine: True' -and $plan -match 'Game dev: True' -and $plan -match 'F:\\Basaltwater') 'Pasted installer did not forward optional feature flags'
    Assert-True ($plan -match 'DRY-RUN MODE ENABLED' -and $plan -match '01\. Update installed Windows packages' -and
        $plan -notmatch 'Step completed in') 'Pasted preview did not display a numbered dry run'
    Assert-True ($plan -match 'Node.js: True, Python: True, Go: True, Node versions: True') 'Pasted preview omitted implicit runtime dependencies'
    $plan = & ([scriptblock]::Create($safe)) -Profile agent_windows -Claude -Antigravity -Plan 6>&1 | Out-String
    Assert-True ($plan -match 'Agent tools: gh, claude, antigravity' -and $plan -match 'Node.js: False') 'Provider switches selected the wrong tools'
    $plan = & ([scriptblock]::Create($safe)) -Profile server_wsl -Claude -OpenCode -Antigravity -AgentTool claude -Plan 6>&1 | Out-String
    Assert-True ($plan -match '(?m)^Agent tools: claude, opencode, antigravity\s*$') 'WSL preview lost or duplicated providers'
    Assert-True (-not (Test-Path -LiteralPath (Join-Path $temporary 'Basaltwater\windows-setup.json'))) 'Downloaded preview wrote saved setup'

    # Re-pasting on an installed account must enter its pinned installer even
    # when main is unchanged, or when source updates are explicitly disabled.
    $revision = 'a' * 40
    $source = Join-Path $temporary ('Basaltwater\source\' + $revision)
    New-Item -ItemType Directory -Path (Join-Path $source 'windows') -Force | Out-Null
    Copy-Item -LiteralPath (Join-Path $repo 'windows\Webhook.Common.ps1') -Destination (Join-Path $source 'windows')
    Set-Content -LiteralPath (Join-Path $source 'windows\AgentWorkstation.Common.ps1') -Value @'
function Invoke-NativeAgentSetup { param($Source, $AgentTool, $Node, $Python, $Go, $T3CodeDesktop, [switch]$Plan)
    Write-Host "Saved helper preview: $($AgentTool -join ', ')"
}
'@
    Set-Content -LiteralPath (Join-Path $source 'install.ps1') -Value @'
[CmdletBinding()]
param($Profile, [switch]$Resume, [switch]$NoUpdateSource, [switch]$NoRestartT3, [switch]$NoReboot)
@{ Source = $PSScriptRoot; Resume = [bool]$Resume; NoUpdateSource = [bool]$NoUpdateSource;
   NoRestartT3 = [bool]$NoRestartT3; NoReboot = [bool]$NoReboot } | ConvertTo-Json |
    Set-Content -LiteralPath $env:BASALTWATER_TEST_CAPTURE -Encoding UTF8
'@
    @{ Version = 1; Profile = 'agent_windows'; Revision = $revision; Source = $source;
       OwnerSid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value;
       AgentTool = @('gh', 'codex'); Node = $true; Python = $true; Go = $false;
       T3CodeDesktop = $true; Phase = 'complete' } | ConvertTo-Json |
        Set-Content -LiteralPath (Join-Path $temporary 'Basaltwater\windows-setup.json') -Encoding UTF8
    & ([scriptblock]::Create($safe)) -Profile agent_windows -NoUpdateSource -NoRestartT3 -NoReboot
    $received = Get-Content -LiteralPath $env:BASALTWATER_TEST_CAPTURE -Raw | ConvertFrom-Json
    Assert-True ($received.Source -eq $source -and $received.Resume -and $received.NoUpdateSource -and
        $received.NoRestartT3 -and $received.NoReboot) 'Pasted source opt-out lost the pinned entry or restart opt-out'
    $apply = $safe.Replace("throw 'Plan tried to download source'", "return @{ sha = ('a' * 40) }")
    & ([scriptblock]::Create($apply)) -Profile agent_windows
    $received = Get-Content -LiteralPath $env:BASALTWATER_TEST_CAPTURE -Raw | ConvertFrom-Json
    Assert-True ($received.Source -eq $source -and $received.Resume -and $received.NoUpdateSource -and
        -not $received.NoRestartT3) 'Pasted default rerun failed to enter the unchanged source with normal restart defaults'
    $statePath = Join-Path $temporary 'Basaltwater\windows-setup.json'
    $before = Get-Content -LiteralPath $statePath -Raw
    $legacy = $before | ConvertFrom-Json
    Assert-True (-not ($legacy.ImageMagick -or $legacy.RenderDoc -or $legacy.ObsStudio -or $legacy.Jq -or
        $legacy.MaterialMaker -or $legacy.Blender)) 'Legacy state implicitly selected utilities'
    $ordinary = & ([scriptblock]::Create($safe)) -Profile agent_windows -Claude -Antigravity -Plan 6>&1 | Out-String
    Assert-True ($ordinary -match 'Saved helper preview: gh, codex, claude, antigravity') 'Compatible preview lost saved or added providers'
    $upgrade = & ([scriptblock]::Create($safe)) -Profile agent_windows -ImageMagick -RenderDoc -ObsStudio -Jq -MaterialMaker -Blender -Plan 6>&1 | Out-String
    Assert-True ($upgrade -match 'Python: True' -and $upgrade -match 'ImageMagick: True, RenderDoc: True, OBS Studio: True, jq: True' -and
        $upgrade -match 'Material Maker: True, Blender: True' -and $upgrade -notmatch 'Saved helper preview' -and
        (Get-Content -LiteralPath $statePath -Raw) -ceq $before) 'Upgrade preview lost selections or wrote state'
    $rejected = $false
    try { & ([scriptblock]::Create($safe)) -Profile agent_windows -NoUpdateSource -Jq -Plan 6>$null } catch { $rejected = $true }
    Assert-True $rejected 'Pinned preview accepted an unsupported option'
    $rejected = $false
    try { & ([scriptblock]::Create($safe)) -Profile agent_windows -NoUpdateSource -Jq 6>$null } catch { $rejected = $true }
    Assert-True ($rejected -and (Get-Content -LiteralPath $statePath -Raw) -ceq $before) 'Unsupported pinned package selection changed saved state'
    $entry = Join-Path $source 'install.ps1'
    (Get-Content -LiteralPath $entry -Raw).Replace('param($Profile,', 'param($Profile, [switch]$ImageMagick, [switch]$RenderDoc, [switch]$ObsStudio, [switch]$Jq, [switch]$MaterialMaker, [switch]$Blender,') |
        Set-Content -LiteralPath $entry -Encoding UTF8
    $webhook = 'https://panel.example.invalid/api/v1/notifications#fixture_webhook_token_012345678901'
    $otherWebhook = 'https://hooks.example.invalid/setup?groups=one,two'
    $preview = & ([scriptblock]::Create($safe)) -Profile agent_windows -NotifyWebhook $webhook,$otherWebhook -Plan 6>&1 | Out-String
    Assert-True ($preview -match 'webhook configured: True \(2 destinations' -and $preview -notmatch 'panel\.example|hooks\.example|fixture_webhook' -and
        (Get-Content -LiteralPath $statePath -Raw) -ceq $before) 'Installer preview exposed or saved the webhook'
    $output = & ([scriptblock]::Create($apply)) -Profile agent_windows -Version $revision -Claude -Antigravity -ImageMagick -RenderDoc -ObsStudio -Jq -MaterialMaker -Blender -NotifyWebhook $webhook,$otherWebhook -NotificationLevel warning 6>&1 | Out-String
    & ([scriptblock]::Create($safe)) -Profile agent_windows -NoUpdateSource
    $saved = Get-Content -LiteralPath $statePath -Raw | ConvertFrom-Json
    Assert-True ($saved.ImageMagick -and $saved.RenderDoc -and $saved.ObsStudio -and $saved.Jq -and $saved.Python) 'Refresh lost saved tools or utility selections'
    Assert-True ($saved.MaterialMaker -and $saved.Blender) 'Refresh lost the saved Material Maker or Blender selection'
    Assert-True (($saved.AgentTool -join ',') -ceq 'gh,codex,claude,antigravity') 'Refresh lost saved or added providers'
    . (Join-Path $source 'windows\Webhook.Common.ps1')
    $targets = @(Read-NativeWebhookTargets $saved.ProtectedWebhook)
    Assert-True ($saved.NotificationLevel -eq 'warning' -and $targets.Count -eq 2 -and
        ($targets[0].Url + '#' + $targets[0].Token) -ceq $webhook -and $targets[1].Url -ceq $otherWebhook -and
        $output -notmatch 'panel\.example|hooks\.example|fixture_webhook' -and
        (Get-Content -LiteralPath $statePath -Raw) -notmatch 'panel\.example|hooks\.example|fixture_webhook') 'Downloaded installer lost or exposed webhook settings'
    Write-Host 'Windows installer entry tests passed.'
} finally {
    $env:LOCALAPPDATA = $savedLocal; $env:BASALTWATER_TEST_CAPTURE = $savedCapture
    $resolved = [IO.Path]::GetFullPath($temporary)
    $root = [IO.Path]::GetFullPath([IO.Path]::GetTempPath()).TrimEnd('\') + '\'
    if (-not $resolved.StartsWith($root, [StringComparison]::OrdinalIgnoreCase)) { throw 'Unsafe installer test cleanup path' }
    Remove-Item -LiteralPath $resolved -Recurse -Force
}

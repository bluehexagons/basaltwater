<# Native Windows agent tools and catalogs; no Linux runtime imports. #>
. (Join-Path $PSScriptRoot 'Path.Common.ps1')
. (Join-Path $PSScriptRoot 'PowerShell.Common.ps1')
. (Join-Path $PSScriptRoot 'ShellIntegration.Common.ps1')
. (Join-Path $PSScriptRoot 'SkillInventory.Common.ps1')
. (Join-Path $PSScriptRoot 'SetupOutput.Common.ps1')
. (Join-Path $PSScriptRoot 'WorkstationHealth.Common.ps1')
function Merge-NativePath([string[]]$paths) {
    $seen = @{}
    $entries = @(foreach ($path in $paths) {
        if (-not $path) { continue }
        foreach ($entry in ([Environment]::ExpandEnvironmentVariables($path) -split ';')) {
            $entry = $entry.Trim()
            if (-not $entry) { continue }
            $key = $entry.Trim('"').Replace('/', '\')
            if (-not $key) { continue }
            if ($key.Length -gt 3) { $key = $key.TrimEnd('\') }
            if (-not $seen.ContainsKey($key)) { $seen[$key] = $true; $entry }
        }
    })
    return ($entries -join ';')
}

function Update-NativePath {
    # Retain transient paths supplied by the invoking agent or terminal.
    $env:PATH = Merge-NativePath @($env:PATH, [Environment]::GetEnvironmentVariable('Path', 'Machine'),
                                 [Environment]::GetEnvironmentVariable('Path', 'User'))
}

function Open-NativeUserEnvironment {
    $key = [Microsoft.Win32.Registry]::CurrentUser.CreateSubKey('Environment')
    if (-not $key) { throw 'Could not open the Windows account environment' }
    return $key
}

function Send-NativeEnvironmentChange {
    # Removing an absent variable changes nothing, but .NET still announces it
    # so Explorer passes the new PATH to applications started later. PowerShell 7
    # would turn $null into an empty string and save an empty variable instead.
    [Environment]::SetEnvironmentVariable('BASALTWATER_ENVIRONMENT_NOTICE', [NullString]::Value, 'User')
}

function Add-NativeUserPath([string]$directory) {
    # [Environment] expands %VARIABLES% on read and saves plain text, which would
    # freeze the account's other entries. Edit the stored text and keep its type.
    $changed = $false
    $key = Open-NativeUserEnvironment
    try {
        $saved = $key.GetValue('Path', $null, [Microsoft.Win32.RegistryValueOptions]::DoNotExpandEnvironmentNames)
        $kind = if ($null -eq $saved) { [Microsoft.Win32.RegistryValueKind]::ExpandString } else { $key.GetValueKind('Path') }
        if ($kind -notin @([Microsoft.Win32.RegistryValueKind]::String, [Microsoft.Win32.RegistryValueKind]::ExpandString)) {
            throw 'The Windows account PATH is not text; inspect HKCU\Environment before rerunning setup.'
        }
        $entries = @([string]$saved -split ';' | Where-Object { $_ })
        if ($directory.TrimEnd('\') -notin @($entries | ForEach-Object { [Environment]::ExpandEnvironmentVariables($_).TrimEnd('\') })) {
            $key.SetValue('Path', (@($directory) + $entries -join ';'), $kind)
            $changed = $true
        }
    } finally { $key.Dispose() }
    if ($changed) { Send-NativeEnvironmentChange }
    $env:PATH = Merge-NativePath @($directory, $env:PATH)
}

function Get-NativeCommand([string]$name) {
    # Resolve in PATH order, while excluding npm's policy-blocked .ps1 shims.
    # Searching every .exe before any .cmd can select an older desktop-bundled
    # provider over the freshly installed npm command at the front of PATH.
    $command = Get-Command $name -CommandType Application -All -ErrorAction SilentlyContinue |
        Where-Object { [IO.Path]::GetExtension($_.Source) -in @('.exe', '.cmd') } | Select-Object -First 1
    if ($command) { return $command.Source }
    return $null
}

function Get-NativePortableCommand([string]$name) {
    # Older terminals can lack both the WinGet links and the package PATH entries.
    $package = switch ($name) {
        'uv' { 'astral-sh.uv' }
        'fnm' { 'Schniz.fnm' }
        'ninja' { 'Ninja-build.Ninja' }
        'jq' { 'jqlang.jq' }
        'claude' { 'Anthropic.ClaudeCode' }
        'agy' { 'Google.AntigravityCLI' }
        default { return $null }
    }
    $roots = @((Join-Path $env:LOCALAPPDATA 'Microsoft\WinGet'), (Join-Path $env:ProgramFiles 'WinGet'))
    foreach ($relative in @("Links\$name.exe", "Packages\$($package)_Microsoft.Winget.Source_8wekyb3d8bbwe\$name.exe")) {
        foreach ($root in $roots) {
            $path = Join-Path $root $relative
            if (Test-Path -LiteralPath $path -PathType Leaf) { return $path }
        }
    }
}

function Get-NativeProviderCommand([ValidateSet('codex','claude','opencode','antigravity')][string]$Provider) {
    $name = if ($Provider -eq 'antigravity') { 'agy.exe' } else { $Provider }
    $command = Get-NativeCommand $name
    if ($command) { return $command }
    $fallback = switch ($Provider) {
        'claude' { Join-Path $env:USERPROFILE '.local\bin\claude.exe' }
        'antigravity' { Join-Path $env:LOCALAPPDATA 'agy\bin\agy.exe' }
        default { Join-Path $env:APPDATA "npm\$Provider.cmd" }
    }
    if (Test-Path -LiteralPath $fallback -PathType Leaf) { return $fallback }
    if ($Provider -in @('claude','antigravity')) {
        return Get-NativePortableCommand ([IO.Path]::GetFileNameWithoutExtension($name))
    }
}

function Get-NativeT3Desktop {
    $locations = @(Join-Path $env:LOCALAPPDATA 'Programs\t3code')
    foreach ($key in @('HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\*',
                       'HKLM:\Software\Microsoft\Windows\CurrentVersion\Uninstall\*')) {
        $apps = @(Get-ItemProperty -Path $key -ErrorAction SilentlyContinue |
            Where-Object { $_.PSObject.Properties['DisplayName'] -and $_.DisplayName -like 'T3 Code*' })
        foreach ($app in $apps) {
            if ($app.PSObject.Properties['InstallLocation'] -and $app.InstallLocation) { $locations += $app.InstallLocation }
        }
    }
    foreach ($location in $locations) {
        $app = Get-ChildItem -LiteralPath $location -Filter 'T3 Code*.exe' -File -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($app) { return $app.FullName }
    }
    return $null
}

function Get-NativeGitBash {
    $git = Get-NativeCommand git
    if (-not $git) { return $null }
    $directory = Split-Path -Parent $git
    if (-not $directory) { return $null }
    # Git for Windows exposes git.exe through cmd, bin or mingw64\bin.
    # Resolve its bundled Bash explicitly; bash.exe on PATH can be WSL's shim.
    foreach ($relative in @('..', '..\..')) {
        $root = [IO.Path]::GetFullPath((Join-Path $directory $relative))
        $bash = Join-Path $root 'bin\bash.exe'
        if ((Test-Path -LiteralPath $bash -PathType Leaf) -and
            (Test-Path -LiteralPath (Join-Path $root 'git-bash.exe') -PathType Leaf)) { return $bash }
    }
    return $null
}

function Enable-NativeGitBash([switch]$Plan) {
    Write-Host '  Git Bash: expose git-bash.exe on the account PATH.'
    if ($Plan) { return }
    $bash = Get-NativeGitBash
    if (-not $bash) { throw 'Git Bash is missing from Git for Windows. Repair the Git.Git installation and rerun setup.' }
    # The installation root exposes git-bash.exe without adding Unix tools
    # such as find.exe to the Windows PATH or overriding the user's shell.
    Add-NativeUserPath (Split-Path -Parent (Split-Path -Parent $bash))
}

function Invoke-NativeHostCommand([string]$Command, [string[]]$Arguments, [switch]$Go, [switch]$Uv) {
    # Setup streams output through the invoking shell. Limit overrides to this call.
    $PSNativeCommandUseErrorActionPreference = $false
    $overrides = if ($Uv) {
        # --no-config skips file discovery, but explicit project paths still apply.
        @{ UV_PYTHON = $null; UV_CONFIG_FILE = $null; UV_PROJECT = $null; UV_WORKING_DIR = $null }
    } else { Get-NativeHostOverrides -Go:$Go }
    $saved = @{}
    try {
        foreach ($key in $overrides.Keys) {
            $saved[$key] = [Environment]::GetEnvironmentVariable($key, 'Process')
            Set-Item -LiteralPath "Env:$key" -Value $overrides[$key]
        }
        Push-Location -LiteralPath ([Environment]::SystemDirectory) -ErrorAction Stop
        try { & $Command @Arguments }
        finally { Pop-Location }
    } finally {
        foreach ($key in $saved.Keys) {
            Set-Item -LiteralPath "Env:$key" -Value $saved[$key]
        }
    }
}

function Ensure-NativeTool([string]$name, [string]$packageId, [switch]$Plan) {
    if ($Plan) {
        Write-Host "      WinGet package: $packageId"
        return
    }
    Ensure-WingetPackage $packageId "$name installation"
    Update-NativePath
    $command = Get-NativeCommand $name
    $needsPath = -not $command
    if ($needsPath) { $command = Get-NativePortableCommand $name }
    if (-not $command) { throw "$name is still unavailable. Open a new PowerShell window and rerun setup." }
    if ($name -eq 'go') { Invoke-NativeHostCommand $command version -Go }
    elseif ($name -eq 'node') { Invoke-NativeHostCommand $command '--version' }
    else { & $command --version }
    if ($LASTEXITCODE -ne 0) { throw "$name version check failed (exit code $LASTEXITCODE)" }
    if ($needsPath) { Add-NativeUserPath (Split-Path -Parent $command) }
}

function Test-NativeNpmCodexInUse([string]$Prefix) {
    $scope = [IO.Path]::Combine($Prefix, 'node_modules', '@openai') + '\'
    foreach ($process in Get-Process -Name 'codex','codex-*' -ErrorAction SilentlyContinue) {
        $path = $process.Path
        if (-not $path -or -not $path.StartsWith($scope, [StringComparison]::OrdinalIgnoreCase)) { continue }
        # npm can rename the package before reporting a locked old executable.
        if ($path.Substring($scope.Length) -match '\A(?:codex|\.codex-[^\\]+)\\') { return $true }
    }
    return $false
}

function Ensure-NativeClaude([switch]$Plan) {
    if ($Plan) {
        Write-Host '      Claude Code: reuse the existing executable or install Anthropic.ClaudeCode via WinGet.'
        return
    }
    $command = Get-NativeProviderCommand claude
    if (-not $command) {
        Ensure-WingetPackage Anthropic.ClaudeCode 'Claude Code installation'
        Update-NativePath
        $command = Get-NativeProviderCommand claude
    }
    $probe = Invoke-NativeHealthProbe $command -Provider claude
    if ($probe.State -ne 'ok') { throw "Claude Code version check failed: $($probe.Detail)" }
    if (-not (Get-NativeCommand claude)) { Add-NativeUserPath (Split-Path -Parent $command) }
    Write-Host "  Claude Code available at $command. $($probe.Detail)"
}

function Invoke-NativeAntigravityInstaller {
    $url = 'https://antigravity.google/cli/install.ps1'
    $directory = Join-Path $env:LOCALAPPDATA 'Basaltwater\installer-provenance'
    New-Item -ItemType Directory -Path $directory -Force | Out-Null
    $script = Join-Path $directory ('agy-' + [guid]::NewGuid().ToString('N') + '.ps1')
    $receipt = $script + '.json'
    try {
        $curl = Join-Path $env:SystemRoot 'System32\curl.exe'
        & $curl --disable --location --proto '=https' --proto-redir '=https' --silent --show-error --fail --connect-timeout 15 `
            --max-time 120 --max-filesize 4194304 --output $script $url
        if ($LASTEXITCODE -ne 0) { throw 'Could not download the official Antigravity installer.' }
        $size = (Get-Item -LiteralPath $script).Length
        if ($size -lt 1 -or $size -gt 4194304) { throw 'Antigravity installer is empty or exceeds 4 MiB.' }
        $digest = (Get-FileHash -LiteralPath $script -Algorithm SHA256).Hash.ToLowerInvariant()
        [ordered]@{ schema_version = 1; source = $url; policy = 'vendor-rolling';
            observed_sha256 = $digest; bytes = $size; recorded_at = [DateTime]::UtcNow.ToString('o')
        } | ConvertTo-Json | Set-Content -LiteralPath $receipt -Encoding UTF8 -ErrorAction Stop
        Move-Item -LiteralPath $receipt -Destination (Join-Path $directory 'antigravity.json') -Force -ErrorAction Stop
        Write-Host "  Installing Antigravity via Google's vendor channel (installer SHA-256 $digest)"
        $shellName = if ($PSVersionTable.PSVersion.Major -ge 7) { 'pwsh.exe' } else { 'powershell.exe' }
        & (Join-Path $PSHOME $shellName) -NoLogo -NoProfile -NonInteractive -File $script
        if ($LASTEXITCODE -ne 0) { throw "Google's Antigravity installer failed (exit code $LASTEXITCODE)." }
    } finally {
        Remove-Item -LiteralPath $script, $receipt -Force -ErrorAction SilentlyContinue
    }
}

function Ensure-NativeAntigravity([switch]$Plan, [switch]$ForT3) {
    if ($Plan) {
        Write-Host "      Antigravity CLI: reuse agy.exe or run Google's installer as the current Windows user."
        if ($ForT3) { Write-Host '      Check T3 Code compatibility with agy 1.5.1+ and agy acp --help.' }
        return
    }
    $command = Get-NativeProviderCommand antigravity
    if (-not $command) {
        $destination = Join-Path $env:LOCALAPPDATA 'agy\bin\agy.exe'
        if (Get-Item -LiteralPath $destination -Force -ErrorAction SilentlyContinue) {
            throw "Antigravity cannot run from $destination; inspect the existing entry."
        }
        Invoke-NativeAntigravityInstaller
        Update-NativePath
        $command = Get-NativeProviderCommand antigravity
    }
    $probe = Get-NativeAntigravityHealth $command -ForT3:$ForT3
    if ($probe.State -ne 'ok') { throw "Antigravity CLI version check failed: $($probe.Detail)" }
    if (-not (Get-NativeCommand agy.exe)) { Add-NativeUserPath (Split-Path -Parent $command) }
    Write-Host "  Antigravity CLI available at $command. $($probe.Detail)"
}

function Ensure-NativeGitSettings([switch]$Plan) {
    $git = Get-NativeCommand git
    if (-not $git) {
        if ($Plan) { Write-Host '      Enable Git core.longpaths after Git installation.'; return }
        throw 'Git is unavailable for long-path configuration'
    }
    # Git returns 1 for an unset key, including on a clean Windows account.
    $PSNativeCommandUseErrorActionPreference = $false
    $configured = & $git config --global --get core.longpaths
    $queryExit = $LASTEXITCODE
    if ($queryExit -eq 0) {
        Write-Host "  Git core.longpaths: keep $configured"
        return
    }
    if ($queryExit -ne 1) { throw "Could not read Git long-path configuration (exit code $queryExit)" }
    if ($Plan) { Write-Host '      Enable Git core.longpaths for the current Windows account.'; return }
    & $git config --global core.longpaths true
    if ($LASTEXITCODE -ne 0) { throw "Could not enable Git long-path support (exit code $LASTEXITCODE)" }
    Write-Host '  Enabled Git core.longpaths for the current Windows account.'
}

function Assert-NativeSkillPath([string]$path) {
    if ($path -notmatch '\A[A-Za-z]:[\\/]' -or $path.Substring(2).Contains(':') -or $path -match '[\x00-\x1f]') {
        throw 'Skill paths require an absolute local drive path without streams'
    }
    $linked = Find-NativeReparsePoint ([IO.Path]::GetFullPath($path))
    if ($linked) { throw "Refusing linked skill path: $linked" }
}

function Install-NativeSkill([string]$source, [string]$destination, [switch]$Plan) {
    Assert-NativeSkillPath $source
    Assert-NativeSkillAccess $destination
    $entrypoint = Join-Path $source 'SKILL.md'
    if (-not (Test-Path -LiteralPath $entrypoint -PathType Leaf) -or
        (Get-Content -LiteralPath $entrypoint -Raw) -notmatch 'managed-by: basaltwater') {
        throw "Invalid managed skill source: $source"
    }
    $files = @{}
    foreach ($item in Get-ChildItem -LiteralPath $source -Recurse -Force) {
        $relative = $item.FullName.Substring($source.TrimEnd('\').Length + 1)
        if ($relative -match '(?:\A|\\)__pycache__(?:\\|\z)' -or
            (-not $item.PSIsContainer -and $item.Extension -in @('.pyc', '.pyo'))) { continue }
        Assert-NativeSkillResourcePath $relative
        Assert-NativeSkillPath $item.FullName
        if (-not $item.PSIsContainer) {
            $files[$relative] = (Get-FileHash -LiteralPath $item.FullName -Algorithm SHA256).Hash
        }
    }
    $inventoryPath = Join-Path $destination '.basaltwater-windows-files.json'
    Assert-NativeSkillAccess $inventoryPath
    $inventory = Read-NativeSkillInventory $inventoryPath
    $recorded = $inventory.Files
    # Preflight every source and previously managed destination before any write.
    $toCopy = @(foreach ($relative in $files.Keys) {
        $path = Join-Path $destination $relative
        Assert-NativeSkillAccess $path
        if (-not (Test-Path -LiteralPath $path)) { $relative; continue }
        if (-not (Test-Path -LiteralPath $path -PathType Leaf)) { throw "Skill file is a directory: $path" }
        $digest = (Get-FileHash -LiteralPath $path -Algorithm SHA256).Hash
        if ($digest -eq $files[$relative]) { continue }
        if ($digest -notin $recorded[$relative]) {
            throw "Refusing to replace personal or modified skill file: $path"
        }
        $relative
    })
    $obsolete = @(foreach ($relative in $recorded.Keys) {
        if ($files.ContainsKey($relative)) { continue }
        $path = Join-Path $destination $relative
        Assert-NativeSkillAccess $path
        if (Test-Path -LiteralPath $path -PathType Container) { throw "Skill file is a directory: $path" }
        $relative
    })
    if ($Plan) { return }
    if ($inventory.Complete -eq $true -and -not $toCopy.Count -and -not $obsolete.Count -and
        $recorded.Count -eq $files.Count) {
        $different = @($files.Keys | Where-Object { $recorded[$_].Count -ne 1 -or $files[$_] -notin $recorded[$_] })
        if (-not $different.Count) { return }
    }
    New-Item -ItemType Directory -Path $destination -Force | Out-Null
    # Checkpoint both old and new hashes so an interrupted copy can be resumed.
    $pending = $recorded.Clone()
    foreach ($relative in $files.Keys) {
        $pending[$relative] = @(@($recorded[$relative]) + @($files[$relative]) | Where-Object { $_ } | Select-Object -Unique)
    }
    Write-NativeSkillInventory $inventoryPath $pending
    foreach ($relative in $toCopy) {
        $target = Join-Path $destination $relative
        New-Item -ItemType Directory -Path (Split-Path -Parent $target) -Force | Out-Null
        $temporary = $target + '.' + [guid]::NewGuid().ToString('N') + '.tmp'
        try {
            Copy-Item -LiteralPath (Join-Path $source $relative) -Destination $temporary -Force
            if ((Get-FileHash -LiteralPath $temporary -Algorithm SHA256).Hash -ne $files[$relative]) {
                throw "Skill source changed during copy: $relative"
            }
            if ([IO.File]::Exists($target)) { [IO.File]::Replace($temporary, $target, [NullString]::Value) }
            else { [IO.File]::Move($temporary, $target) }
        } finally { Remove-Item -LiteralPath $temporary -Force -ErrorAction SilentlyContinue }
    }
    foreach ($relative in $obsolete) {
        $path = Join-Path $destination $relative
        if ((Test-Path -LiteralPath $path -PathType Leaf) -and
            (Get-FileHash -LiteralPath $path -Algorithm SHA256).Hash -in $recorded[$relative]) {
            Remove-Item -LiteralPath $path
        }
    }
    Write-NativeSkillInventory $inventoryPath $files -Complete
}

function Write-NativeSkillInventory([string]$path, [hashtable]$files, [switch]$Complete) {
    $temporary = $path + '.' + [guid]::NewGuid().ToString('N') + '.tmp'
    try {
        @{ Version = 1; Files = $files; Complete = [bool]$Complete } | ConvertTo-Json -Depth 5 | Set-Content -LiteralPath $temporary -Encoding UTF8
        Move-Item -LiteralPath $temporary -Destination $path -Force
    } finally {
        if (Test-Path -LiteralPath $temporary) { Remove-Item -LiteralPath $temporary }
    }
}

function Get-NativeAgentSkillNames([string]$Source) {
    $path = Join-Path $Source 'windows\agent-skills.json'
    $catalog = Get-Content -LiteralPath $path -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($catalog.version -ne 1 -or $catalog.skills -isnot [array] -or -not $catalog.skills.Count) {
        throw "Invalid native agent skill catalog: $path"
    }
    $names = @($catalog.skills)
    foreach ($name in $names) {
        if ($name -isnot [string] -or $name.Length -gt 64 -or $name -cnotmatch '\Abasaltwater-[a-z0-9-]+\z') {
            throw "Invalid native agent skill name in $path"
        }
    }
    if (@($names | Select-Object -Unique).Count -ne $names.Count) { throw "Duplicate native agent skills in $path" }
    return $names
}

function Invoke-NativeAgentSetup {
    [CmdletBinding()]
    param([Parameter(Mandatory=$true)][string]$Source,
          [string[]]$AgentTool = @(), [switch]$Node, [switch]$Python,
          [switch]$Go, [switch]$NodeVersions, [switch]$GameDev, [switch]$ShaderTools, [switch]$Godot, [switch]$Sunshine, [switch]$AvTools,
          [switch]$ImageMagick, [switch]$RenderDoc, [switch]$ObsStudio, [switch]$Jq, [switch]$MaterialMaker, [switch]$Blender,
          [string]$StorageRoot = '',
          [switch]$T3CodeDesktop, [switch]$SkipWingetUpgrade, [switch]$Plan)
    $selected = @('gh')
    foreach ($selection in $AgentTool) {
        foreach ($tool in $selection.Split(',') | ForEach-Object { $_.Trim().ToLowerInvariant() }) {
            if ($tool -notin @('gh', 'codex', 'claude', 'opencode', 'antigravity')) { throw "Unsupported native agent tool: $tool" }
            $selected += $tool
        }
    }
    $AgentTool = @($selected | Select-Object -Unique)
    if (-not @($AgentTool | Where-Object { $_ -in @('codex', 'claude', 'opencode', 'antigravity') }).Count) {
        throw 'Agent setup requires -AgentTool codex, claude, opencode, or antigravity; no provider is selected by default.'
    }
    $Source = [IO.Path]::GetFullPath($Source)
    $skillNames = @(Get-NativeAgentSkillNames $Source)
    . (Join-Path $Source 'windows\Cli.Common.ps1')
    if ($StorageRoot) {
        . (Join-Path $Source 'windows\DevelopmentStorage.Common.ps1')
        $StorageRoot = Resolve-NativeStorageRoot $StorageRoot
    }
    if ($GameDev -or $ShaderTools) {
        . (Join-Path $Source 'windows\GameDevelopment.Common.ps1')
        if (-not $Plan) {
            Update-NativePath
            if (-not (Test-NativeGameToolsPresent -GameDev:$GameDev -ShaderTools:$ShaderTools)) {
                Assert-NativeGameSpace $StorageRoot
            }
        }
    }
    if ($GameDev) { $Python = $true; $Go = $true; $NodeVersions = $true }
    $npmAgents = @($AgentTool | Where-Object { $_ -in @('codex', 'opencode') })
    $catalogs = Get-NativeSkillCatalogs $AgentTool
    $steps = [ordered]@{}
    if ($StorageRoot) {
        $steps['Preparing development storage'] = { Set-NativeDevelopmentStorage $StorageRoot -Plan:$Plan }
    }
    $packageStep = if ($SkipWingetUpgrade) { 'Checking WinGet (skip bulk package upgrade)' }
                   else { 'Updating installed Windows packages (winget upgrade --all)' }
    $steps[$packageStep] = {
        if ($Plan) { return }
        Ensure-Winget
        if (-not $SkipWingetUpgrade) { Update-WingetPackages }
        Update-NativePath
    }
    $steps['Configuring Git, Git Bash and GitHub CLI'] = {
        Ensure-NativeTool git Git.Git -Plan:$Plan
        Enable-NativeGitBash -Plan:$Plan
        Ensure-NativeGitSettings -Plan:$Plan
        Ensure-NativeTool gh GitHub.cli -Plan:$Plan
    }
    if ($Node -or $npmAgents.Count) {
        $steps['Installing Node.js LTS'] = { Ensure-NativeTool node OpenJS.NodeJS.LTS -Plan:$Plan }
    }
    $steps['Installing selected coding agents'] = {
        foreach ($tool in $npmAgents) {
            $package = if ($tool -eq 'codex') { '@openai/codex' } else { '@opencode/cli@latest' }
            Write-Host "  $tool via npm: $package (current user)"
            if ($Plan) { continue }
            $prefix = Join-Path $env:APPDATA 'npm'
            if ($tool -eq 'opencode' -and (Test-Path -LiteralPath (Join-Path $prefix 'node_modules\opencode-ai'))) {
                throw 'OpenCode 1.x shares the opencode command and database. Close OpenCode, back up its data and remove the legacy opencode-ai package from this npm prefix before rerunning setup.'
            }
            $shim = Join-Path $prefix "$tool.cmd"
            $previouslyInstalled = Test-Path -LiteralPath $shim -PathType Leaf
            $deferred = $tool -eq 'codex' -and $previouslyInstalled -and (Test-NativeNpmCodexInUse $prefix)
            $installExit = 0
            if ($deferred) {
                Write-Warning 'Codex npm update deferred because the managed package is in use. Close Codex sessions and rerun setup from a separate PowerShell window to update it.'
            } else {
                $npm = Get-NativeCommand npm
                if (-not $npm) { throw 'npm.cmd is unavailable after Node installation; repair Node.js and rerun setup.' }
                Invoke-NativeHostCommand $npm @('install', '--global', '--prefix', $prefix, $package)
                $installExit = $LASTEXITCODE
            }
            if ($installExit -ne 0 -and -not $previouslyInstalled) {
                throw "$tool npm installation failed (exit code $installExit)"
            }
            $probe = Invoke-NativeHealthProbe $shim -Provider $tool
            if ($probe.State -ne 'ok') {
                $detail = $probe.Detail
                if ($tool -eq 'opencode') {
                    $detail += ' Check that npm allowed the @opencode/cli postinstall script to prepare its Windows executable.'
                }
                if ($installExit -ne 0) { $detail = "npm exited with code $installExit. $detail" }
                if ($deferred) { $detail += ' Close Codex sessions and rerun setup to repair the package.' }
                throw "$tool version check failed: $detail"
            }
            if ($installExit -ne 0) {
                Write-Warning "$tool npm update failed (exit code $installExit). The installed command passed its version check. Review the npm output before retrying."
            }
            Add-NativeUserPath $prefix
            Write-Host "  $($probe.Detail)"
        }
        if ('claude' -in $AgentTool) { Ensure-NativeClaude -Plan:$Plan }
        if ('antigravity' -in $AgentTool) { Ensure-NativeAntigravity -Plan:$Plan -ForT3:$T3CodeDesktop }
    }
    if ($Python) {
        $steps['Installing host Python and uv'] = {
            Ensure-NativeTool uv astral-sh.uv -Plan:$Plan
            if ($Plan) { return }
            $uv = Get-NativeCommand uv
            Invoke-NativeHostCommand $uv @('python', 'install', '--default', '--no-config') -Uv
            if ($LASTEXITCODE -ne 0) { throw "Python installation failed (exit code $LASTEXITCODE)" }
            $bin = Invoke-NativeHostCommand $uv @('python', 'dir', '--bin', '--no-config') -Uv
            if ($LASTEXITCODE -ne 0 -or -not $bin) { throw 'Could not locate uv Python executables' }
            Add-NativeUserPath ($bin | Select-Object -Last 1)
        }
    }
    if ($Go) { $steps['Installing Go'] = { Ensure-NativeTool go GoLang.Go -Plan:$Plan } }
    if ($NodeVersions) {
        $steps['Preparing fnm for project Node.js versions'] = {
            Ensure-NativeTool fnm Schniz.fnm -Plan:$Plan
            Write-Host '  Use fnm to install and select the version for your project.'
        }
    }
    if ($GameDev -or $ShaderTools) {
        $steps['Installing selected game development and shader tools'] = {
            Install-NativeGameTools -GameDev:$GameDev -ShaderTools:$ShaderTools -Plan:$Plan -StorageRoot $StorageRoot
        }
    }
    if ($Godot) {
        $steps['Installing Godot'] = {
            . (Join-Path $Source 'windows\Godot.Common.ps1')
            Install-NativeGodot -Plan:$Plan
        }
    }
    if ($AvTools) {
        $steps['Installing audio and video tools'] = {
            . (Join-Path $Source 'windows\Media.Common.ps1')
            Install-NativeAvTools -Plan:$Plan
        }
    }
    if ($ImageMagick -or $RenderDoc -or $ObsStudio -or $Jq -or $MaterialMaker -or $Blender) {
        . (Join-Path $Source 'windows\OptionalTools.Common.ps1')
        $utilities = @(foreach ($package in Get-NativeUtilityPackages) {
            if ($PSBoundParameters[$package.Option]) { $package }
        })
        $steps['Installing selected Windows utilities'] = { Install-NativeUtilities $utilities -Plan:$Plan }
    }
    if ($Sunshine) {
        $steps['Installing and configuring Sunshine'] = {
            . (Join-Path $Source 'windows\Sunshine.Common.ps1')
            Install-NativeSunshine -Plan:$Plan
        }
    }
    if ($T3CodeDesktop) {
        $steps['Installing T3 Code desktop'] = {
            if ($Plan) {
                Write-Host '      WinGet package: T3Tools.T3Code. Configure startup at login.'
                return
            }
            Ensure-WingetPackage T3Tools.T3Code 'T3 Code desktop installation'
            if (-not (Get-NativeT3Desktop)) { throw 'T3 Code desktop was not detected after installation' }
        }
    }
    $steps['Installing managed agent skills'] = {
        foreach ($catalog in $catalogs.Keys) {
            if (-not $catalogs[$catalog]) { continue }
            foreach ($skill in $skillNames) {
                Install-NativeSkill (Join-Path $Source "common\agent_skills\$skill") `
                    (Join-Path $env:USERPROFILE "$catalog\$skill") -Plan:$Plan
            }
            Write-Host "  $($skillNames.Count) managed skills in $(Join-Path $env:USERPROFILE $catalog)"
        }
    }
    $steps['Installing basaltw and shell integration'] = {
        Install-NativeCli -Source $Source -Plan:$Plan
        Install-NativeShellIntegration -Source $Source -StorageRoot $StorageRoot -Plan:$Plan
    }
    Write-Host "Agent tools: $($AgentTool -join ', ')"
    Invoke-WindowsSetupSteps $steps -Plan:$Plan
}

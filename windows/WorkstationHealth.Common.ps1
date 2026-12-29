<# Read-only native workstation checks; no installer or authentication commands. #>
function Import-NativeHealthOutputType {
    if ('Basaltwater.HealthOutput' -as [type]) { return }
    Add-Type -TypeDefinition @'
using System;
using System.IO;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading.Tasks;
namespace Basaltwater {
    public static class HealthOutput {
        public static async Task<string> Drain(TextReader reader, bool llvm) {
            var text = new StringBuilder(512);
            var buffer = new char[4096];
            bool started = false, ended = false;
            int count;
            while ((count = await reader.ReadAsync(buffer, 0, buffer.Length).ConfigureAwait(false)) != 0) {
                for (int i = 0; i < count; i++) {
                    char c = buffer[i];
                    if (!started && Char.IsWhiteSpace(c)) continue;
                    started = true;
                    if (!llvm && (c == '\r' || c == '\n')) ended = true;
                    if (!ended && text.Length < 512) text.Append(c);
                }
            }
            string prefix = text.ToString();
            if (llvm) {
                // clang-tidy and llvm-symbolizer print banners before the version.
                // Never publish arbitrary subsequent lines from the bounded prefix.
                Match version = Regex.Match(prefix, @"(?m)^[ \t]*LLVM version ([0-9]+\.[0-9]+\.[0-9]+)\b");
                if (version.Success) return "LLVM version " + version.Groups[1].Value;
                prefix = prefix.Split('\r', '\n')[0];
            }
            return prefix.TrimEnd();
        }
    }
}
'@
}

function Get-NativeHostOverrides([switch]$Go) {
    if ($Go) {
        # Even "go version" can download the toolchain selected by go.mod or go.work.
        return @{ GOTOOLCHAIN = 'local'; GOWORK = 'off'; GOPROXY = 'off'; GOENV = 'off'; GOFLAGS = $null }
    }
    # npm and provider shims can load project modules or write coverage on --version.
    return @{ NODE_OPTIONS = $null; NODE_V8_COVERAGE = $null }
}

function Start-NativeHealthProbe {
    # Returns before the tool finishes. Every probe needs Complete- or
    # Clear-NativeHealthProbe, which end its process tree.
    param([string]$Command,
          [ValidateSet('--version', '-version', 'version', 'i', '--headless --version', 'acp --help')][string]$Arguments = '--version',
          [ValidateRange(1, 300)][int]$TimeoutSeconds = 30,
          [switch]$RequireOutput, [switch]$LLVM, [switch]$ForT3,
          [ValidateSet('codex','claude','opencode','antigravity')][string]$Provider)
    $probe = [pscustomobject]@{ Arguments = $Arguments; TimeoutSeconds = $TimeoutSeconds; Provider = $Provider
        RequireOutput = [bool]$RequireOutput; ForT3 = [bool]$ForT3
        Process = $null; Job = $null; Gate = $null; Running = $false; Output = $null; Errors = $null; Clock = $null
        Result = [pscustomobject]@{ State = 'failed'; Command = $Command; Detail = 'Version probe could not complete; check the executable and its process cleanup.' } }
    if (-not $Command) {
        $probe.Result = [pscustomobject]@{ State = 'missing'; Command = $null; Detail = 'Not found; open a fresh terminal or reconcile setup.' }
        return $probe
    }
    $info = New-Object Diagnostics.ProcessStartInfo
    # Gate the wrapper before executing vendor code, so descendants inherit
    # containment even when the vendor's root exits before its pipes close.
    $gateName = 'Local\BasaltwaterHealth-' + [guid]::NewGuid().ToString('N')
    $literal = $Command.Replace("'", "''")
    $target = $literal; $targetArguments = $Arguments
    if ([IO.Path]::GetExtension($Command) -in @('.cmd', '.bat')) {
        # Expand the quoted path once from a child-only variable. This preserves
        # literal percent/exclamation text without CALL or delayed expansion.
        $info.EnvironmentVariables['BASALTWATER_HEALTH_COMMAND'] = $Command
        $target = (Join-Path $env:SystemRoot 'System32\cmd.exe').Replace("'", "''")
        $targetArguments = '/d /v:off /s /c ""%BASALTWATER_HEALTH_COMMAND%" ' + $Arguments + '"'
    }
    # Inherit raw output handles instead of PowerShell's line-buffered native
    # pipeline, which could itself buffer an arbitrarily long vendor line.
    $code = "`$ErrorActionPreference = 'Stop'; `$gate = [Threading.EventWaitHandle]::OpenExisting('$gateName'); try { if (-not `$gate.WaitOne(30000)) { exit 1 } } finally { `$gate.Dispose() }; " +
        "`$info = New-Object Diagnostics.ProcessStartInfo; `$info.FileName = '$target'; `$info.Arguments = '$targetArguments'; `$info.UseShellExecute = `$false; `$info.CreateNoWindow = `$true; `$info.RedirectStandardOutput = `$true; `$info.RedirectStandardError = `$true; " +
        '$probe = [Diagnostics.Process]::Start($info); try { $stdout = $probe.StandardOutput.BaseStream.CopyToAsync([Console]::OpenStandardOutput()); $stderr = $probe.StandardError.BaseStream.CopyToAsync([Console]::OpenStandardError()); $probe.WaitForExit(); if (-not $stdout.Wait(5000) -or -not $stderr.Wait(5000)) { exit 1 }; exit $probe.ExitCode } finally { $probe.Dispose() }'
    $info.FileName = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
    $info.Arguments = '-NoProfile -NonInteractive -ExecutionPolicy Bypass -OutputFormat Text -EncodedCommand ' +
        [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($code))
    $info.EnvironmentVariables.Remove('PSModulePath')
    $info.WorkingDirectory = [Environment]::SystemDirectory
    $overrides = Get-NativeHostOverrides
    if ($Arguments -eq 'version') { $overrides += Get-NativeHostOverrides -Go }
    foreach ($key in $overrides.Keys) {
        if ($null -eq $overrides[$key]) { $info.EnvironmentVariables.Remove($key) }
        else { $info.EnvironmentVariables[$key] = $overrides[$key] }
    }
    # Even a version-only FFmpeg invocation can write a report to the current directory.
    $info.EnvironmentVariables.Remove('FFREPORT')
    switch ($Provider) {
        'claude' { $info.EnvironmentVariables['DISABLE_AUTOUPDATER'] = '1' }
        'opencode' { $info.EnvironmentVariables['OPENCODE_DISABLE_AUTOUPDATE'] = 'true' }
        'antigravity' { $info.EnvironmentVariables['AGY_CLI_DISABLE_AUTO_UPDATE'] = 'true' }
    }
    $info.UseShellExecute = $false
    $info.CreateNoWindow = $true
    $info.RedirectStandardOutput = $true
    $info.RedirectStandardError = $true
    try {
        . (Join-Path $PSScriptRoot 'GitHubRunner.Common.ps1')
        Import-RunnerJobType
        Import-NativeHealthOutputType
        $probe.Process = New-Object Diagnostics.Process
        $probe.Process.StartInfo = $info
        $probe.Gate = [Threading.EventWaitHandle]::new($false, 'ManualReset', $gateName)
        $probe.Clock = [Diagnostics.Stopwatch]::StartNew()
        if (-not $probe.Process.Start()) { throw 'Could not start version probe' }
        $probe.Running = $true
        $probe.Job = [Basaltwater.ProcessJob]::new($probe.Process.Handle)
        $probe.Output = [Basaltwater.HealthOutput]::Drain($probe.Process.StandardOutput, [bool]$LLVM)
        # Discard stderr: vendor diagnostics can contain sensitive configuration.
        $probe.Errors = $probe.Process.StandardError.BaseStream.CopyToAsync([IO.Stream]::Null)
        $null = $probe.Gate.Set()
    } catch { Clear-NativeHealthProbe $probe }
    return $probe
}

function Test-NativeHealthProbeSettled($Probe) {
    return -not $Probe.Running -or $Probe.Process.HasExited -or $Probe.Clock.Elapsed.TotalSeconds -ge $Probe.TimeoutSeconds
}

function Clear-NativeHealthProbe($Probe) {
    if (-not $Probe.Process) { return }
    try {
        if ($Probe.Job) { $Probe.Job.TerminateAndWait(5000) }
        elseif ($Probe.Running -and -not $Probe.Process.HasExited) {
            $Probe.Process.Kill()
            if (-not $Probe.Process.WaitForExit(5000)) { throw 'Probe wrapper did not stop' }
        }
    } catch {
        $Probe.Result.State = 'failed'; $Probe.Result.Detail = 'Version probe process cleanup could not be confirmed.'
    } finally {
        if ($Probe.Job) { $Probe.Job.Dispose() }
        if ($Probe.Gate) { $Probe.Gate.Dispose() }
        $Probe.Process.Dispose()
        $Probe.Process = $null; $Probe.Job = $null; $Probe.Gate = $null; $Probe.Running = $false
    }
}

function Complete-NativeHealthProbe($Probe) {
    $result = $Probe.Result
    if (-not $Probe.Running) { return $result }
    $Arguments = $Probe.Arguments; $Provider = $Probe.Provider; $ForT3 = $Probe.ForT3; $RequireOutput = $Probe.RequireOutput
    try {
        $remaining = [Math]::Max(0, $Probe.TimeoutSeconds * 1000 - $Probe.Clock.ElapsedMilliseconds)
        if (-not $Probe.Process.WaitForExit([int]$remaining)) {
            $result.State = 'timed-out'; $result.Detail = "Version probe exceeded $($Probe.TimeoutSeconds) seconds."
        } else {
            if (-not $Probe.Output.Wait(5000) -or -not $Probe.Errors.Wait(5000)) { throw 'Version probe output did not close' }
            if ($Probe.Process.ExitCode -ne 0) {
                $result.Detail = "Version probe exited with code $($Probe.Process.ExitCode)."
            } else {
                $version = $Probe.Output.GetAwaiter().GetResult()
                if ($Arguments -eq 'acp --help') {
                    # agy writes help to stderr. Like T3, check only the exit code.
                    $result.State = 'ok'
                    $result.Detail = 'ACP help exited successfully.'
                } elseif ($Provider) {
                    $semver = '[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?'
                    $pattern = switch ($Provider) {
                        'codex' { "\Acodex-cli\s+v?($semver)\z" }
                        'claude' { "\Av?($semver)\s+\(Claude Code\)\z" }
                        'opencode' { '\A(?:opencode\s+)?v?(2\.[0-9]+\.[0-9]+)\z' }
                        'antigravity' {
                            if ($ForT3) { '\A(?:v|agy_acp_server_)?([0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?)\z' }
                            else { "\A(?:(?:agy|antigravity(?: cli)?)\s+)?(?:v|agy_acp_server_)?($semver)\z" }
                        }
                    }
                    if ($version -match $pattern) {
                        if ($Provider -eq 'antigravity' -and $ForT3) {
                            $release = $null
                            if (-not [version]::TryParse($Matches[1].Split('-')[0], [ref]$release) -or
                                $release -lt [version]'1.5.1') {
                                $result.Detail = 'T3 Code requires Antigravity 1.5.1 or newer. Update agy using its original installation method.'
                                return $result
                            }
                        }
                        if ($Provider -eq 'opencode') {
                            $openCodeVersion = $null
                            if (-not [version]::TryParse($Matches[1], [ref]$openCodeVersion)) {
                                $result.Detail = 'OpenCode did not report a recognizable version.'
                                return $result
                            }
                            if ($openCodeVersion -lt [version]'2.2.6') {
                                $result.Detail = 'OpenCode 2.2.6 or newer is required for CVE-2026-154438. Update from the stable OpenCode 2 channel.'
                                return $result
                            }
                        }
                        $result.State = 'ok'
                        $result.Detail = if ($Provider -eq 'antigravity') {
                            "Version $($Matches[1]); sign-in unverified."
                        } else { $version }
                    } elseif ($Provider -eq 'antigravity' -and $ForT3) {
                        $result.Detail = 'T3 Code cannot recognize this agy version. Check the executable on PATH and update Antigravity.'
                    } elseif ($Provider -eq 'opencode') {
                        $result.Detail = 'Expected stable OpenCode 2.x. Check for a legacy opencode-ai installation or a competing command on PATH.'
                    } else {
                        $result.Detail = "$Provider did not report a recognizable version."
                    }
                } elseif ($RequireOutput -and -not $version) {
                    $result.Detail = 'Version probe produced no output.'
                } else {
                    $result.State = 'ok'
                    $result.Detail = if ($version) { $version } else { 'Version probe exited successfully.' }
                }
            }
        }
    } catch { $result.State = 'failed' }
    finally { Clear-NativeHealthProbe $Probe }
    return $result
}

function Invoke-NativeHealthProbe {
    # Start-NativeHealthProbe validates these options and sets their defaults.
    param([string]$Command, [string]$Arguments, [int]$TimeoutSeconds, [switch]$RequireOutput,
          [switch]$LLVM, [switch]$ForT3, [string]$Provider)
    $probe = Start-NativeHealthProbe @PSBoundParameters
    return Complete-NativeHealthProbe $probe
}

function Invoke-NativeHealthProbes([object[]]$Requests, [ValidateRange(0, 16)][int]$Limit = 0) {
    # Process startup dominates a version check, so overlap a few of them.
    # Results keep the request order, and each probe keeps its own deadline.
    if (-not $Limit) { $Limit = [Math]::Max(1, [Math]::Min(6, [Math]::Floor([Environment]::ProcessorCount / 2))) }
    $results = New-Object object[] $Requests.Count
    $running = [ordered]@{}
    $next = 0
    try {
        while ($next -lt $Requests.Count -or $running.Count) {
            while ($next -lt $Requests.Count -and $running.Count -lt $Limit) {
                $request = $Requests[$next]
                $running["$next"] = Start-NativeHealthProbe @request
                $next++
            }
            $settled = @($running.Keys | Where-Object { Test-NativeHealthProbeSettled $running[$_] })
            foreach ($key in $settled) {
                $results[[int]$key] = Complete-NativeHealthProbe $running[$key]
                $running.Remove($key)
            }
            if (-not $settled.Count) { Start-Sleep -Milliseconds 20 }
        }
    } finally {
        foreach ($key in @($running.Keys)) { Clear-NativeHealthProbe $running[$key] }
    }
    return $results
}

function Get-NativeAntigravityProbes([string]$Command, [switch]$ForT3, [int]$TimeoutSeconds = 30) {
    @{ Command = $Command; Provider = 'antigravity'; TimeoutSeconds = $TimeoutSeconds; ForT3 = $ForT3 }
    if ($ForT3) { @{ Command = $Command; Provider = 'antigravity'; Arguments = 'acp --help'; TimeoutSeconds = $TimeoutSeconds } }
}

function Get-NativeAntigravityHealth {
    # Results holds finished Get-NativeAntigravityProbes checks when the caller ran them.
    param([string]$Command, [switch]$ForT3, [ValidateRange(1, 300)][int]$TimeoutSeconds = 30, [object[]]$Results)
    if (-not $Results) { $Results = @(Invoke-NativeHealthProbes @(Get-NativeAntigravityProbes $Command -ForT3:$ForT3 $TimeoutSeconds)) }
    $check = $Results[0]
    if ($ForT3 -and $check.State -eq 'ok') {
        $acp = $Results[1]
        if ($acp.State -ne 'ok') {
            $check.State = $acp.State
            $check.Detail += ' T3 Code requires a working agy acp --help command. Check or update the selected executable.'
        } else { $check.Detail += ' ACP help available.' }
    }
    return $check
}

function Get-NativePythonHealth {
    param([string]$Command, [ValidateRange(1, 300)][int]$TimeoutSeconds = 30, $Result)
    $check = if ($Result) { $Result } else { Invoke-NativeHealthProbe $Command -RequireOutput -TimeoutSeconds $TimeoutSeconds }
    if ($check.State -eq 'ok') {
        $version = $null
        if ($check.Detail -notmatch '\APython ([0-9]+\.[0-9]+)\.[0-9]+(?:(?:a|b|rc)[0-9]+)?\z' -or
            -not [version]::TryParse($Matches[1], [ref]$version)) {
            $check.State = 'failed'
            $check.Detail = 'Expected a Python 3.11 or newer version response.'
        } elseif ($version -lt [version]'3.11') {
            $check.State = 'failed'
            $check.Detail += ' is older than the required Python 3.11.'
        }
    }
    if ($command -like '*\Microsoft\WindowsApps\*' -and $check.State -ne 'ok') {
        $check.Detail += ' Microsoft Store alias did not provide a usable Python; use the project uv environment or adjust App execution aliases.'
    }
    return $check
}

function Get-NativeT3DesktopHealth {
    param([string]$Command)
    $version = $null
    if ($Command) {
        try {
            $candidate = (Get-Item -LiteralPath $Command -ErrorAction Stop).VersionInfo.ProductVersion
            # Metadata is optional and untrusted; do not publish arbitrary text
            # or start Electron to obtain an installed version.
            if ($candidate -is [string] -and $candidate.Length -le 128 -and
                $candidate -cmatch '\A[0-9]+\.[0-9]+\.[0-9]+(?:\.[0-9]+)?(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?\z') {
                $version = $candidate
            }
        } catch {
            # Keep executable discovery usable when version resources are absent
            # or unreadable, without exposing OS/vendor error details.
        }
    }
    $detail = if (-not $Command) { 'Desktop executable not found.' }
        elseif ($version) { "Installed desktop version: $version. The app was not launched; verify the running version in About and qualify provider/terminal readiness separately." }
        else { 'Desktop executable found; installed version unavailable. The app was not launched; verify the running version in About.' }
    return [pscustomobject]@{ Name = 't3-desktop'; State = $(if ($Command) { 'ok' } else { 'missing' });
        Command = $Command; InstalledVersion = $version; Detail = $detail }
}

function Get-NativeWorkstationHealth {
    param($Saved, [ValidateRange(1, 300)][int]$TimeoutSeconds = 30)
    $checks = New-Object 'Collections.Generic.List[object]'
    # Resolve every version check first, then overlap their processes. Results
    # follow the setup, compiler and storage order used by earlier reports.
    $requests = New-Object 'Collections.Generic.List[object]'
    $planned = New-Object 'Collections.Generic.List[object]'
    $plan = { param($Kind, $Name, $Command, [object[]]$Probes)
        $planned.Add(@{ Kind = $Kind; Name = $Name; Command = $Command; First = $requests.Count; Count = $Probes.Count })
        foreach ($request in $Probes) { $requests.Add($request) }
    }
    $complete = $Saved.Phase -eq 'complete'
    $checks.Add([pscustomobject]@{ Name = 'setup'; State = $(if ($complete) { 'ok' } else { 'failed' });
        Command = $null; Detail = "Saved setup phase: $($Saved.Phase)." })
    $selected = { param($Name) return $Saved.PSObject.Properties[$Name] -and [bool]$Saved.$Name }
    $tools = @('winget', 'git', 'git-bash', 'gh', 'pwsh')
    if ($Saved.PSObject.Properties['AgentTool']) {
        foreach ($tool in $Saved.AgentTool) {
            if ($tool -notin @('gh', 'codex', 'claude', 'opencode', 'antigravity')) { throw 'Unsupported provider in saved Windows setup' }
            $tools += $tool
        }
    }
    # Setup installs npm providers' runtime even without explicit Node selection.
    if ((& $selected 'Node') -or 'codex' -in $tools -or 'opencode' -in $tools) { $tools += @('node', 'npm') }
    if ((& $selected 'Python') -or (& $selected 'GameDev')) { $tools += @('uv', 'python') }
    if ((& $selected 'Go') -or (& $selected 'GameDev')) { $tools += 'go' }
    if ((& $selected 'NodeVersions') -or (& $selected 'GameDev')) { $tools += 'fnm' }
    if (& $selected 'GameDev') {
        $cpp = $null; $cppState = 'missing'
        $cppDetail = 'Visual Studio 2022 C++ tools and Windows SDK discovery; compile/build qualification is separate.'
        try {
            $cpp = Get-NativeVisualStudio
            if ($cpp -and (Test-NativeWindowsSdk)) { $cppState = 'ok' }
        } catch { $cppState = 'failed'; $cppDetail = 'Visual Studio/Windows SDK discovery failed; inspect the vendor installation.' }
        $checks.Add([pscustomobject]@{ Name = 'cpp'; State = $cppState; Command = $cpp; Detail = $cppDetail })
        $tools += @('cmake', 'ctest', 'ninja', 'clang', 'clang-format', 'clang-tidy', 'llvm-symbolizer', '7z')
    }
    if (& $selected 'ShaderTools') {
        $shader = Get-NativeGameCommand glslang @(Get-NativeShaderDirectories)
        $shaderName = if ($shader) { 'glslang' } else { 'glslangValidator' }
        $tools += $shaderName
    }
    if (& $selected 'Godot') { $tools += 'godot' }
    if (& $selected 'AvTools') {
        . (Join-Path $PSScriptRoot 'Media.Common.ps1')
        foreach ($name in @('ffmpeg','ffprobe')) {
            $command = Get-NativeMediaCommand $name
            & $plan 'media' $name $command @(Get-NativeMediaProbe $command $TimeoutSeconds)
        }
    }
    . (Join-Path $PSScriptRoot 'OptionalTools.Common.ps1')
    foreach ($package in Get-NativeUtilityPackages) {
        if (& $selected $package.Option) {
            foreach ($name in $package.Commands) {
                & $plan 'utility' $name $null @(Get-NativeUtilityProbe $name $TimeoutSeconds)
            }
        }
    }
    foreach ($name in $tools | Select-Object -Unique) {
        if ($name -in @('codex', 'claude', 'opencode', 'antigravity')) {
            $command = Get-NativeProviderCommand $name
            if ($name -eq 'antigravity') {
                & $plan 'antigravity' $name $command @(Get-NativeAntigravityProbes $command -ForT3:(& $selected 'T3CodeDesktop') $TimeoutSeconds)
            } else { & $plan 'tool' $name $command @(@{ Command = $command; Provider = $name; TimeoutSeconds = $TimeoutSeconds }) }
            continue
        }
        $command = switch ($name) {
            'winget' { Get-NativeCommand winget.exe }
            'python' { Get-NativeCommand python.exe }
            default { Get-NativeCommand $name }
        }
        if (-not $command -and $name -in @('uv', 'fnm')) { $command = Get-NativePortableCommand $name }
        if ($name -eq 'git-bash') { $command = Get-NativeGitBash }
        if ($name -eq 'pwsh') { $command = Get-NativePowerShell7 }
        if ($name -eq 'godot' -and (-not $command -or
            $command -eq (Join-Path $env:LOCALAPPDATA 'Basaltwater\bin\godot.cmd'))) {
            $command = Get-NativeGodotPackageCommand
        } elseif ($name -in @('cmake', 'ctest', 'ninja', 'clang', 'clang-format', 'clang-tidy', 'llvm-symbolizer', '7z', 'glslang', 'glslangValidator')) {
            $command = Get-NativeGameCommand $name @(Get-NativeGameDirectories $name)
        }
        $arguments = switch ($name) { 'go' { 'version' }; '7z' { 'i' }; 'godot' { '--headless --version' }; default { '--version' } }
        # Godot can be a GUI build with no attached console. All other
        # commands here must produce output, even when a shim exits zero.
        & $plan 'tool' $name $command @(@{ Command = $command; Arguments = $arguments; TimeoutSeconds = $TimeoutSeconds
            RequireOutput = $name -ne 'godot'; LLVM = $name -in @('clang-tidy', 'llvm-symbolizer') })
    }
    $results = @(Invoke-NativeHealthProbes $requests.ToArray())
    foreach ($item in $planned) {
        $found = @(if ($item.Count) { $results[$item.First..($item.First + $item.Count - 1)] })
        $name = $item.Name
        $check = switch ($item.Kind) {
            'media' { Get-NativeMediaHealth $name $item.Command -Result $found[0] }
            'utility' { Get-NativeUtilityHealth $name -Result $(if ($found.Count) { $found[0] }) }
            'antigravity' { Get-NativeAntigravityHealth $item.Command -ForT3:($found.Count -gt 1) -Results $found }
            default { if ($name -eq 'python') { Get-NativePythonHealth $item.Command -Result $found[0] } else { $found[0] } }
        }
        if ($name -eq 'winget' -and $check.State -ne 'ok') {
            $check.Detail += ' Check the App Installer execution alias and run winget --version in a fresh terminal before refreshing.'
        }
        $check | Add-Member -NotePropertyName Name -NotePropertyValue $name -Force
        $checks.Add($check)
    }
    if (& $selected 'T3CodeDesktop') {
        $readiness = Get-NativeDesktopReadiness
        $readinessError=$null
        if($readiness -is [Collections.IDictionary]){$readinessError=$readiness['error']}
        elseif($readiness.PSObject.Properties['error']){$readinessError=$readiness.error}
        $checks.Add([pscustomobject]@{ Name = 'desktop-session'; State = $(if ($readiness.healthy) { 'ok' } else { 'failed' });
            Command = 'basaltw desktop doctor'; Detail = $(if ($readiness.healthy) {
                'Interactive desktop and Windows API readiness; no screenshot or input performed. Rendering, audio and streaming require qualification.'
            } else {
                $detail='Desktop readiness did not complete. Inspect desktop doctor in the intended login session.'
                if($readinessError -is [string] -and $readinessError){$detail+=' Reason: '+$readinessError.Substring(0,[Math]::Min(512,$readinessError.Length))}
                $detail
            }) })
        $desktop = Get-NativeT3Desktop
        $checks.Add((Get-NativeT3DesktopHealth $desktop))
        $checks.Add((Get-NativeT3LoginHealth $Saved.Source))
    }
    if (& $selected 'Sunshine') {
        $sunshine = Get-NativeSunshineHealth
        $checks.Add([pscustomobject]@{ Name = 'sunshine'; State = $sunshine.State; Command = 'SunshineService'; Detail = $sunshine.Detail })
    }
    if ($Saved.PSObject.Properties['StorageRoot'] -and $Saved.StorageRoot) {
        $storageState = 'ok'; $detail = 'Configured storage volume and managed directory paths are valid.'
        try { Assert-NativeDevelopmentStorage $Saved.StorageRoot }
        catch { $storageState = 'failed'; $detail = 'Storage directories or saved cache variables are missing, changed or unsafe; check the mounted NTFS volume and rerun setup.' }
        $checks.Add([pscustomobject]@{ Name = 'storage'; State = $storageState; Command = $Saved.StorageRoot; Detail = $detail })
    }
    return [pscustomobject]@{ Schema = 1; Platform = 'windows'; Profile = $Saved.Profile;
        Revision = $Saved.Revision; Phase = $Saved.Phase;
        Healthy = @($checks | Where-Object { $_.State -ne 'ok' }).Count -eq 0; Checks = @($checks.ToArray()) }
}

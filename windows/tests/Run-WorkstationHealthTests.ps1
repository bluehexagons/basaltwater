<# Offline doctor tests; executable fixtures and state live only in a temporary directory. #>
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
function Assert-True([bool]$Condition, [string]$Message) { if (-not $Condition) { throw $Message } }
$windows = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
. (Join-Path $windows 'AgentWorkstation.Common.ps1')
$temporary = Join-Path ([IO.Path]::GetTempPath()) ('basaltwater-health-' + [guid]::NewGuid().ToString('N'))
$savedMode = $env:BASALTWATER_HEALTH_FIXTURE_MODE
$savedPid = $env:BASALTWATER_HEALTH_FIXTURE_PID
New-Item -ItemType Directory -Path $temporary | Out-Null
try {
    $batch = Join-Path $temporary ('version & %PATH% ! (test) ' + [char]0x03bb + "'s.cmd")
    Set-Content -LiteralPath $batch -Encoding ASCII -Value '@echo off', 'echo batch-version', 'exit /b 0'
    $result = Invoke-NativeHealthProbe $batch
    Assert-True ($result.State -eq 'ok' -and $result.Detail -eq 'batch-version') 'Batch/Unicode/punctuation version probe failed'
    Assert-True ((Invoke-NativeHealthProbe '').State -eq 'missing') 'Missing tool was reported healthy'
    Assert-True ((Invoke-NativeHealthProbe (Join-Path $temporary 'missing.exe')).State -eq 'failed') 'Failed process start was reported healthy'

    $fixture = Join-Path $temporary 'health fixture.exe'
    Add-Type -OutputAssembly $fixture -OutputType ConsoleApplication -TypeDefinition @'
using System;
using System.IO;
using System.Threading;
[assembly: System.Reflection.AssemblyInformationalVersion("0.1.7+fixture")]
public class HealthProbeFixture {
    public static int Main(string[] args) {
        string mode = Environment.GetEnvironmentVariable("BASALTWATER_HEALTH_FIXTURE_MODE");
        if (mode == "host") {
            if (Environment.CurrentDirectory != Environment.SystemDirectory ||
                Environment.GetEnvironmentVariable("NODE_OPTIONS") != null ||
                Environment.GetEnvironmentVariable("NODE_V8_COVERAGE") != null) return 25;
            if (args[0] == "version" && (Environment.GetEnvironmentVariable("GOTOOLCHAIN") != "local" ||
                Environment.GetEnvironmentVariable("GOWORK") != "off" ||
                Environment.GetEnvironmentVariable("GOPROXY") != "off" ||
                Environment.GetEnvironmentVariable("GOENV") != "off" ||
                Environment.GetEnvironmentVariable("GOFLAGS") != null)) return 26;
            Console.WriteLine("fixture version");
            return 0;
        }
        if (mode == "fail") { Console.Error.WriteLine("private vendor diagnostic"); return 23; }
        if (mode == "blank") return 0;
        if (mode == "llvm") {
            Console.WriteLine("llvm-symbolizer\nLLVM (http://llvm.org/):\n  LLVM version 23.1.7\nprivate build info");
            return 0;
        }
        if (mode != null && mode.StartsWith("agy")) {
            if (Environment.GetEnvironmentVariable("AGY_CLI_DISABLE_AUTO_UPDATE") != "true") return 24;
            if (args[0] == "acp") {
                if (args.Length != 2 || args[1] != "--help") return 25;
                Console.Error.WriteLine("private ACP help");
                return mode == "agy-no-acp" ? 23 : 0;
            }
            if (mode == "agy-old") { Console.WriteLine("1.5.0"); return 0; }
            if (mode == "agy-t3") { Console.WriteLine("agy_acp_server_1.5.1"); return 0; }
            if (mode == "agy-no-acp") { Console.WriteLine("1.5.32"); return 0; }
            Console.WriteLine(mode == "agy" ? "agy 1.5.27" : "private vendor output");
            return 0;
        }
        if (mode == "claude") {
            if (Environment.GetEnvironmentVariable("DISABLE_AUTOUPDATER") != "1") return 27;
            Console.WriteLine("2.1.123 (Claude Code)");
            return 0;
        }
        if (mode == "opencode" || mode == "opencode-legacy" || mode == "opencode-affected" || mode == "opencode-patched") {
            if (Environment.GetEnvironmentVariable("OPENCODE_DISABLE_AUTOUPDATE") != "true") return 28;
            switch (mode) {
                case "opencode-legacy": Console.WriteLine("1.19.6"); break;
                case "opencode-affected": Console.WriteLine("opencode v2.2.5"); break;
                case "opencode-patched": Console.WriteLine("2.2.6"); break;
                default: Console.WriteLine("opencode v2.5.1"); break;
            }
            return 0;
        }
        if (mode == "codex") { Console.WriteLine("codex-cli 0.177.4"); return 0; }
        if (mode == "flood") {
            string chunk = new string('x', 8192);
            for (int i = 0; i < 2048; i++) { Console.Out.Write(chunk); Console.Error.Write(chunk); }
            return 0;
        }
        if (mode == "orphan") {
            var info = new System.Diagnostics.ProcessStartInfo();
            info.FileName = System.Reflection.Assembly.GetExecutingAssembly().Location;
            info.UseShellExecute = false; info.CreateNoWindow = true;
            info.EnvironmentVariables["BASALTWATER_HEALTH_FIXTURE_MODE"] = "hang";
            using (var child = System.Diagnostics.Process.Start(info)) {
                while (!File.Exists(Environment.GetEnvironmentVariable("BASALTWATER_HEALTH_FIXTURE_PID"))) Thread.Sleep(10);
            }
            return 0;
        }
        if (mode == "hang") {
            File.WriteAllText(Environment.GetEnvironmentVariable("BASALTWATER_HEALTH_FIXTURE_PID"),
                System.Diagnostics.Process.GetCurrentProcess().Id.ToString());
            Thread.Sleep(30000);
        }
        Console.WriteLine(String.Join(" ", args));
        return 0;
    }
}
'@
    $result = Get-NativeT3DesktopHealth $fixture
    Assert-True ($result.InstalledVersion -eq '0.1.7+fixture') 'Desktop health did not read executable product-version metadata'
    $env:BASALTWATER_HEALTH_FIXTURE_MODE = ''
    $result = Invoke-NativeHealthProbe $fixture -Arguments '--headless --version'
    Assert-True ($result.State -eq 'ok' -and $result.Detail -eq '--headless --version') 'Version arguments changed across the native boundary'
    & {
        . (Join-Path $windows 'AgentWorkstation.Common.ps1')
        $env:BASALTWATER_HEALTH_FIXTURE_MODE = 'host'
        $project = @{ GOTOOLCHAIN = 'auto'; GOWORK = 'fixture.work'; GOPROXY = 'direct'; GOENV = 'fixture.env'
            GOFLAGS = '-modfile=fixture.mod'; NODE_OPTIONS = '--require=./fixture.cjs'; NODE_V8_COVERAGE = $temporary }
        $original = @{}
        Push-Location -LiteralPath $temporary
        try {
            foreach ($key in $project.Keys) {
                $original[$key] = [Environment]::GetEnvironmentVariable($key)
                Set-Item -LiteralPath "Env:$key" -Value $project[$key]
            }
            foreach ($argument in @('version','--version')) {
                $result = Invoke-NativeHealthProbe $fixture -Arguments $argument
                Assert-True ($result.State -eq 'ok' -and $result.Detail -eq 'fixture version') 'Host probe inherited project settings'
            }
            function Ensure-WingetPackage { }
            function Update-NativePath { }
            function Get-NativeCommand { return 'Mock-HostVersion' }
            function Mock-HostVersion {
                Assert-True ($PWD.Path -eq [Environment]::SystemDirectory) 'Setup used project directory'
                if ($args[0] -eq 'version') {
                    Assert-True ($env:GOTOOLCHAIN -eq 'local' -and $env:GOWORK -eq 'off' -and -not $env:GOFLAGS) 'Setup inherited Go project selection'
                } else {
                    Assert-True (-not $env:NODE_OPTIONS -and -not $env:NODE_V8_COVERAGE) 'Setup inherited Node hooks'
                }
                $global:LASTEXITCODE = 0
            }
            Ensure-NativeTool go GoLang.Go
            Ensure-NativeTool node OpenJS.NodeJS.LTS
            function Mock-HostFailure { throw 'fixture failure' }
            try { Invoke-NativeHostCommand Mock-HostFailure version -Go } catch { if ($_.Exception.Message -ne 'fixture failure') { throw } }
            Assert-True ($PWD.Path -eq $temporary) 'Host checks changed the caller directory'
            foreach ($key in $project.Keys) {
                Assert-True ([Environment]::GetEnvironmentVariable($key) -eq $project[$key]) "Host checks changed $key"
            }
        } finally {
            Pop-Location
            foreach ($key in $original.Keys) { Set-Item -LiteralPath "Env:$key" -Value $original[$key] }
        }
    }
    $savedAutoUpdate = $env:AGY_CLI_DISABLE_AUTO_UPDATE
    $env:BASALTWATER_HEALTH_FIXTURE_MODE = 'agy'
    $result = Invoke-NativeHealthProbe $fixture -Provider antigravity
    Assert-True ($result.State -eq 'ok' -and $result.Detail -eq 'Version 1.5.27; sign-in unverified.' -and
        $env:AGY_CLI_DISABLE_AUTO_UPDATE -eq $savedAutoUpdate) 'Antigravity version check changed the parent environment or lost the version'
    $env:BASALTWATER_HEALTH_FIXTURE_MODE = 'agy-invalid'
    $result = Invoke-NativeHealthProbe $fixture -Provider antigravity
    Assert-True ($result.State -eq 'failed' -and $result.Detail -notmatch 'private') 'Antigravity doctor published unrecognized version output'
    $env:BASALTWATER_HEALTH_FIXTURE_MODE = 'agy-old'
    Assert-True ((Get-NativeAntigravityHealth $fixture).State -eq 'ok') 'Standalone agy required T3 compatibility'
    $result = Get-NativeAntigravityHealth $fixture -ForT3
    Assert-True ($result.State -eq 'failed' -and $result.Detail -match '1\.5\.1') 'T3 accepted an older restricted agy'
    $env:BASALTWATER_HEALTH_FIXTURE_MODE = 'agy-t3'
    $result = Get-NativeAntigravityHealth $fixture -ForT3
    Assert-True ($result.State -eq 'ok' -and $result.Detail -match '1\.5\.1.*ACP help available' -and
        $result.Detail -notmatch 'private') 'T3 rejected the first supported agy or leaked help output'
    $env:BASALTWATER_HEALTH_FIXTURE_MODE = 'agy-no-acp'
    $result = Get-NativeAntigravityHealth $fixture -ForT3
    Assert-True ($result.State -eq 'failed' -and $result.Detail -match 'acp --help' -and
        $result.Detail -notmatch 'private') 'T3 accepted an agy without ACP or leaked its help output'
    foreach ($provider in @('codex','claude','opencode')) {
        $env:BASALTWATER_HEALTH_FIXTURE_MODE = $provider
        Assert-True ((Invoke-NativeHealthProbe $fixture -Provider $provider).State -eq 'ok') "Current $provider banner failed"
        $env:BASALTWATER_HEALTH_FIXTURE_MODE = 'blank'
        Assert-True ((Invoke-NativeHealthProbe $fixture -Provider $provider).State -eq 'failed') "$provider passed without reporting a version"
    }
    $env:BASALTWATER_HEALTH_FIXTURE_MODE = 'opencode-legacy'
    $result = Invoke-NativeHealthProbe $fixture -Provider opencode
    Assert-True ($result.State -eq 'failed' -and $result.Detail -match 'OpenCode 2.x') 'Doctor claimed OpenCode 1.x met setup requirements'
    $env:BASALTWATER_HEALTH_FIXTURE_MODE = 'opencode-affected'
    $result = Invoke-NativeHealthProbe $fixture -Provider opencode
    Assert-True ($result.State -eq 'failed' -and $result.Detail -match 'CVE-2026-154438') 'An affected OpenCode release passed the setup and doctor probe'
    $env:BASALTWATER_HEALTH_FIXTURE_MODE = 'opencode-patched'
    Assert-True ((Invoke-NativeHealthProbe $fixture -Provider opencode).State -eq 'ok') 'The first patched OpenCode release failed the setup and doctor probe'
    & {
        $savedPaths = @{ USERPROFILE = $env:USERPROFILE; LOCALAPPDATA = $env:LOCALAPPDATA
            APPDATA = $env:APPDATA; ProgramFiles = $env:ProgramFiles }
        try {
            foreach ($key in $savedPaths.Keys) { Set-Item -LiteralPath "Env:$key" -Value (Join-Path $temporary $key) }
            $fallbacks = @{
                codex = Join-Path $env:APPDATA 'npm\codex.cmd'
                opencode = Join-Path $env:APPDATA 'npm\opencode.cmd'
                claude = Join-Path $env:USERPROFILE '.local\bin\claude.exe'
                antigravity = Join-Path $env:LOCALAPPDATA 'Microsoft\WinGet\Links\agy.exe'
            }
            function Get-NativeCommand { return $null }
            foreach ($provider in $fallbacks.Keys) {
                Assert-True (-not (Get-NativeProviderCommand $provider)) "Absent $provider was found"
                New-Item -ItemType File -Path $fallbacks[$provider] -Force | Out-Null
                Assert-True ((Get-NativeProviderCommand $provider) -eq $fallbacks[$provider]) "Stale PATH hid $provider"
            }
            Remove-Item -LiteralPath $fallbacks.claude
            $wingetClaude = Join-Path $env:ProgramFiles 'WinGet\Packages\Anthropic.ClaudeCode_Microsoft.Winget.Source_8wekyb3d8bbwe\claude.exe'
            New-Item -ItemType File -Path $wingetClaude -Force | Out-Null
            Assert-True ((Get-NativeProviderCommand claude) -eq $wingetClaude) 'Machine WinGet Claude was not discovered'
            function Get-NativeCommand { return 'C:\fixture\preferred.exe' }
            Assert-True ((Get-NativeProviderCommand claude) -eq 'C:\fixture\preferred.exe') 'Fallback overrode PATH selection'
        } finally {
            foreach ($key in $savedPaths.Keys) { Set-Item -LiteralPath "Env:$key" -Value $savedPaths[$key] }
        }
    }
    $env:BASALTWATER_HEALTH_FIXTURE_MODE = 'blank'
    $result = Get-NativePythonHealth $fixture
    Assert-True ($result.State -eq 'failed' -and $result.Detail -match 'no output') 'Required version output was treated as optional'
    $env:BASALTWATER_HEALTH_FIXTURE_MODE = 'llvm'
    $result = Invoke-NativeHealthProbe $fixture -LLVM
    Assert-True ($result.State -eq 'ok' -and $result.Detail -ceq 'LLVM version 23.1.7') 'LLVM banner hid the version or leaked later lines'
    $env:BASALTWATER_HEALTH_FIXTURE_MODE = 'fail'
    $result = Invoke-NativeHealthProbe $fixture
    Assert-True ($result.State -eq 'failed' -and $result.Detail -match '23' -and
        ($result | ConvertTo-Json) -notmatch 'private vendor diagnostic') 'Failed probe lost its exit code or exposed stderr'
    $env:BASALTWATER_HEALTH_FIXTURE_MODE = 'flood'
    $result = Invoke-NativeHealthProbe $fixture
    Assert-True ($result.State -eq 'ok' -and $result.Detail -ceq ('x' * 512)) 'Flooded probe failed to drain both streams with bounded retained output'
    # Call the collector directly too: it must drain all input while retaining
    # only the bounded first line, rather than truncating after full buffering.
    foreach ($llvm in @($false, $true)) {
        $reader = New-Object IO.StringReader("`n  fixture-version  `r`nignored")
        try { Assert-True ([Basaltwater.HealthOutput]::Drain($reader, $llvm).GetAwaiter().GetResult() -eq 'fixture-version') 'First-line output changed' }
        finally { $reader.Dispose() }
    }
    $env:BASALTWATER_HEALTH_FIXTURE_MODE = 'orphan'
    $env:BASALTWATER_HEALTH_FIXTURE_PID = Join-Path $temporary 'orphan.pid'
    $result = Invoke-NativeHealthProbe $fixture
    Assert-True ($result.State -eq 'failed') 'Inherited pipes were reported healthy before descendant cleanup'
    $probeId = [int][IO.File]::ReadAllText($env:BASALTWATER_HEALTH_FIXTURE_PID)
    Assert-True (-not (Get-Process -Id $probeId -ErrorAction SilentlyContinue)) 'Descendant survived an exited version wrapper'
    $env:BASALTWATER_HEALTH_FIXTURE_MODE = 'hang'
    $env:BASALTWATER_HEALTH_FIXTURE_PID = Join-Path $temporary 'probe.pid'
    # Include the real PowerShell wrapper's startup in the deadline. A one-second
    # budget can expire before the fixture starts on a busy native workstation.
    $result = Invoke-NativeHealthProbe $fixture -TimeoutSeconds 5
    Assert-True ($result.State -eq 'timed-out') 'Hanging version probe did not time out'
    $probeId = [int][IO.File]::ReadAllText($env:BASALTWATER_HEALTH_FIXTURE_PID)
    Assert-True (-not (Get-Process -Id $probeId -ErrorAction SilentlyContinue)) 'Timed-out version process survived cleanup'

    # Overlapped probes keep request order, separate deadlines and full cleanup.
    $env:BASALTWATER_HEALTH_FIXTURE_MODE = ''
    $results = @(Invoke-NativeHealthProbes @(
        @{ Command = $fixture; Arguments = '--headless --version' }, @{ Command = '' }, @{ Command = $batch },
        @{ Command = (Join-Path $temporary 'missing.exe') }, @{ Command = $fixture; Arguments = 'version'; RequireOutput = $true }) -Limit 2)
    Assert-True (($results.State -join ',') -eq 'ok,missing,ok,failed,ok' -and $results[0].Detail -eq '--headless --version' -and
        $results[2].Detail -eq 'batch-version' -and $results[4].Detail -eq 'version') 'Overlapped probes lost their order or options'
    Assert-True (@(Invoke-NativeHealthProbes @()).Count -eq 0) 'An empty probe list produced results'
    $env:BASALTWATER_HEALTH_FIXTURE_MODE = 'hang'
    $env:BASALTWATER_HEALTH_FIXTURE_PID = Join-Path $temporary 'overlap.pid'
    $clock = [Diagnostics.Stopwatch]::StartNew()
    $results = @(Invoke-NativeHealthProbes @(@{ Command = $fixture; TimeoutSeconds = 5 }, @{ Command = $batch; TimeoutSeconds = 20 }) -Limit 2)
    Assert-True (($results.State -join ',') -eq 'timed-out,ok' -and $clock.Elapsed.TotalSeconds -lt 15) 'A hanging probe changed another result or its own deadline'
    $probeId = [int][IO.File]::ReadAllText($env:BASALTWATER_HEALTH_FIXTURE_PID)
    Assert-True (-not (Get-Process -Id $probeId -ErrorAction SilentlyContinue)) 'Timed-out overlapped probe survived cleanup'
    & {
        # An error while others run must still end their process trees.
        function Complete-NativeHealthProbe($Probe) { throw 'fixture collection failure' }
        Remove-Item -LiteralPath $env:BASALTWATER_HEALTH_FIXTURE_PID
        $caught = $null
        try { Invoke-NativeHealthProbes @(@{ Command = $fixture; TimeoutSeconds = 20 }, @{ Command = $fixture; TimeoutSeconds = 5 }) -Limit 2 }
        catch { $caught = $_ }
        Assert-True ($caught -and $caught.Exception.Message -eq 'fixture collection failure') 'Collection failure was hidden'
        $probeId = [int][IO.File]::ReadAllText($env:BASALTWATER_HEALTH_FIXTURE_PID)
        Assert-True (-not (Get-Process -Id $probeId -ErrorAction SilentlyContinue)) 'A failed collection abandoned a running probe'
    }

    $gui = Join-Path $temporary 'health GUI.exe'
    Add-Type -OutputAssembly $gui -OutputType WindowsApplication -TypeDefinition @'
public class HealthGuiFixture {
    public static int Main() { System.Threading.Thread.Sleep(250); return 19; }
}
'@
    $result = Invoke-NativeHealthProbe $gui
    Assert-True ($result.State -eq 'failed' -and $result.Detail -match '19') 'GUI version probe did not wait for its exit code'

    & {
        # Discovery and system interactions are mocked; only real probe lifecycle
        # is exercised above. Any attempt to apply setup fails this test.
        function Ensure-WingetPackage { throw 'Doctor tried to install a package' }
        function Add-NativeUserPath { throw 'Doctor tried to change PATH' }
        function Set-NativeGodotExecutable { throw 'Doctor tried to persist Godot discovery' }
        function Get-NativeCommand($Name) {
            if ($Name -eq 'winget.exe') {
                if ($script:MissingWinget) { return $null }
                return 'C:\fixture\winget.exe'
            }
            if ($Name -eq 'winget') { throw 'Doctor must resolve the WinGet executable used by setup' }
            if ($Name -eq 'npm' -and $script:MissingNpm) { return $null }
            if ($Name -eq 'go' -and $script:MissingGo) { return $null }
            if ($Name -eq 'python.exe') {
                if ($script:StorePython) { return 'C:\Users\fixture\AppData\Local\Microsoft\WindowsApps\python.exe' }
                return 'C:\fixture\python.exe'
            }
            if ($Name -eq 'godot') { return Join-Path $env:LOCALAPPDATA 'Basaltwater\bin\godot.cmd' }
            if ($Name -eq 'agy.exe') { return 'C:\fixture\agy.exe' }
            return 'C:\fixture\' + $Name + '.exe'
        }
        function Get-NativeGameDirectories($Name) { return @('C:\vendor') }
        function Get-NativeShaderDirectories { return @('C:\shader') }
        function Get-NativeGameCommand($Name, $Directories) { return 'C:\vendor\' + $Name + '.exe' }
        function Get-NativeGodotPackageCommand { return 'C:\package\Godot_console.exe' }
        function Get-NativeVisualStudio { return 'C:\VS2022' }
        function Test-NativeWindowsSdk { return $true }
        function Get-NativeT3Desktop { if (-not $script:MissingT3) { return 'C:\T3 Code.exe' } }
        function Get-Item($LiteralPath, $ErrorAction) {
            Assert-True ($LiteralPath -eq 'C:\T3 Code.exe') 'Unexpected desktop metadata path'
            $script:T3MetadataReads++
            if ($script:T3MetadataFailure) { throw 'private metadata failure' }
            if ($script:T3MetadataAbsent) { return [pscustomobject]@{} }
            return [pscustomobject]@{ VersionInfo = [pscustomobject]@{ ProductVersion = $script:T3Version } }
        }
        function Get-NativeGitBash { if (-not $script:MissingGitBash) { return 'C:\Git\bin\bash.exe' } }
        function Get-NativePowerShell7 { if (-not $script:MissingPowerShell) { return 'C:\fixture\pwsh.exe' } }
        function Get-NativeDesktopReadiness {
            $value=@{healthy=(-not $script:LockedDesktop)}
            if($script:DesktopFailure){$value.error=$script:DesktopFailure}
            if($script:ReadinessObject){return [pscustomobject]$value}
            return $value
        }
        function Get-NativeSunshineHealth {
            return [pscustomobject]@{ State = $(if ($script:BadSunshine) { 'failed' } else { 'ok' }); Detail = 'fixture service' }
        }
        function Get-NativeT3LoginHealth($Source) {
            $state = if ($script:BadLogin) { 'failed' } else { 'ok' }
            return [pscustomobject]@{ Name = 't3-login'; State = $state; Command = $null; Detail = 'fixture task' }
        }
        function Set-NativeDevelopmentStorage { throw 'Doctor applied storage configuration' }
        function Assert-NativeDevelopmentStorage($StorageRoot) {
            if ($script:BadStorage) { throw 'unavailable volume' }
        }
        function Invoke-NativeHealthProbe($Command, $Arguments, $TimeoutSeconds, [switch]$RequireOutput, [switch]$LLVM, $Provider) {
            $script:Probes += [pscustomobject]@{ Command = $Command; Arguments = $Arguments;
                RequireOutput = [bool]$RequireOutput; Provider = $Provider; LLVM = [bool]$LLVM }
            $state = if (-not $Command) { 'missing' } elseif (($Command -like '*codex*' -and $script:BrokenCodex) -or
                ($Command -like '*\winget.exe' -and $script:BrokenWinget) -or
                ($Command -like '*WindowsApps*' -and $script:BrokenPython)) { 'failed' } else { 'ok' }
            $detail = if ($Command -like '*\python.exe') { $script:PythonVersion } else { 'fixture version' }
            return [pscustomobject]@{ State = $state; Command = $Command; Detail = $detail }
        }
        # Doctor overlaps version checks. Route each one through the single-probe mock.
        function Invoke-NativeHealthProbes([object[]]$Requests) { foreach ($request in $Requests) { Invoke-NativeHealthProbe @request } }
        $saved = [pscustomobject]@{ Profile = 'agent_windows'; Revision = 'a' * 40; Phase = 'complete'; Source = 'C:\source';
            AgentTool = @('gh', 'codex', 'claude', 'opencode'); Node = $true; GameDev = $true;
            ShaderTools = $true; Godot = $true; Sunshine = $true; T3CodeDesktop = $true; StorageRoot = 'F:\coding'; Secret = 'never-publish' }
        $script:Probes = @(); $script:MissingGo = $false; $script:StorePython = $false; $script:MissingNpm = $false
        $script:BadStorage = $false; $script:BrokenCodex = $false
        $script:BrokenPython = $false; $script:BadLogin = $false; $script:BadSunshine = $false
        $script:PythonVersion = 'Python 3.11.0'
        $script:MissingWinget = $false; $script:BrokenWinget = $false
        $script:MissingPowerShell = $false; $script:LockedDesktop = $false; $script:MissingGitBash = $false
        $script:DesktopFailure=$null;$script:ReadinessObject=$false
        $script:MissingT3=$false;$script:T3MetadataFailure=$false;$script:T3MetadataAbsent=$false
        $script:T3MetadataReads=0;$script:T3Version='0.1.7'
        $report = Get-NativeWorkstationHealth $saved -TimeoutSeconds 1
        Assert-True $report.Healthy 'Complete healthy selection did not pass'
        $desktop = @($report.Checks | Where-Object Name -eq 't3-desktop')[0]
        Assert-True ($desktop.InstalledVersion -eq '0.1.7' -and $desktop.Detail -match 'running version') 'Installed desktop version was not distinguished from the running app'
        Assert-True (@($script:Probes | Where-Object { $_.Command -like '*T3 Code.exe' }).Count -eq 0) 'Doctor launched the desktop to determine its version'
        foreach ($version in @('0.1.8-rc.1+fixture', '0.1.7.0', $null, '', "private`nmetadata", ('1' * 129))) {
            $script:T3Version = $version
            $report = Get-NativeWorkstationHealth $saved
            $desktop = @($report.Checks | Where-Object Name -eq 't3-desktop')[0]
            if ($version -in @('0.1.8-rc.1+fixture', '0.1.7.0')) {
                Assert-True ($desktop.InstalledVersion -eq $version) 'Valid desktop version metadata was lost'
            } else {
                Assert-True ($null -eq $desktop.InstalledVersion -and $desktop.Detail -match 'unavailable' -and
                    ($desktop | ConvertTo-Json) -notmatch 'private|metadata') 'Invalid or absent version metadata was published'
            }
            Assert-True $report.Healthy 'Optional version metadata changed executable discovery health'
        }
        $script:T3Version = '0.1.7'
        foreach ($failure in @('T3MetadataAbsent', 'T3MetadataFailure')) {
            Set-Variable -Name $failure -Scope Script -Value $true
            $report = Get-NativeWorkstationHealth $saved
            $desktop = @($report.Checks | Where-Object Name -eq 't3-desktop')[0]
            Assert-True ($null -eq $desktop.InstalledVersion -and $desktop.Detail -match 'unavailable' -and
                ($desktop | ConvertTo-Json) -notmatch 'private') 'Unreadable version metadata leaked diagnostics or became a version'
            Set-Variable -Name $failure -Scope Script -Value $false
        }
        $reads = $script:T3MetadataReads
        $script:MissingT3 = $true
        $report = Get-NativeWorkstationHealth $saved
        $desktop = @($report.Checks | Where-Object Name -eq 't3-desktop')[0]
        Assert-True ($desktop.State -eq 'missing' -and $null -eq $desktop.InstalledVersion -and
            $script:T3MetadataReads -eq $reads -and -not $report.Healthy) 'Missing desktop was probed or reported healthy'
        $script:MissingT3 = $false; $script:T3Version = '0.1.7'; $script:Probes = @()
        $report = Get-NativeWorkstationHealth $saved -TimeoutSeconds 1
        Assert-True (($report | ConvertTo-Json -Depth 5) -notmatch 'never-publish|Secret') 'Doctor exposed arbitrary saved fields'
        Assert-True (@($script:Probes | Where-Object { $_.Command -like '*\codex.exe' }).Count -eq 1) 'Provider was probed more than once'
        Assert-True (@($script:Probes | Where-Object { $_.Command -like '*Godot_console.exe' -and $_.Arguments -eq '--headless --version' }).Count -eq 1) 'Doctor did not resolve the managed Godot launcher to its executable'
        foreach ($probe in $script:Probes) {
            if ($probe.Provider) { continue }
            Assert-True ($probe.RequireOutput -eq ($probe.Arguments -ne '--headless --version')) "Unexpected output requirement for $($probe.Command)"
        }
        Assert-True (@($script:Probes | Where-Object { $_.Command -like '*\go.exe' -and $_.Arguments -eq 'version' }).Count -eq 1) 'Game bundle dependencies or Go arguments were lost'
        Assert-True (@($script:Probes | Where-Object LLVM).Count -eq 2) 'Expected both multiline LLVM tools to use version extraction'
        $script:MissingGitBash = $true
        $report = Get-NativeWorkstationHealth $saved
        Assert-True (-not $report.Healthy -and @($report.Checks | Where-Object { $_.Name -eq 'git-bash' -and $_.State -eq 'missing' }).Count -eq 1) 'Missing Git Bash was reported healthy'
        $script:MissingGitBash = $false
        $script:MissingPowerShell = $true
        $report = Get-NativeWorkstationHealth $saved
        Assert-True (-not $report.Healthy -and @($report.Checks | Where-Object { $_.Name -eq 'pwsh' -and $_.State -eq 'missing' }).Count -eq 1) 'Missing stable PowerShell 7 was reported healthy'
        $script:MissingPowerShell = $false; $script:LockedDesktop = $true
        $report = Get-NativeWorkstationHealth $saved
        Assert-True (-not $report.Healthy -and @($report.Checks | Where-Object { $_.Name -eq 'desktop-session' -and $_.State -eq 'failed' }).Count -eq 1) 'Locked desktop readiness was reported healthy'
        foreach($asObject in @($false,$true)){
            $script:ReadinessObject=$asObject;$script:DesktopFailure='Desktop controller busy; '+('x'*600)
            $report=Get-NativeWorkstationHealth $saved
            $desktop=@($report.Checks|Where-Object Name -eq 'desktop-session')[0]
            Assert-True (-not $report.Healthy -and $desktop.Detail -match 'controller busy' -and
                $desktop.Detail.Length -lt 700 -and $desktop.Detail -notmatch 'locked') 'Doctor hid or failed to bound the actual busy reason'
        }
        $script:DesktopFailure=$null;$script:ReadinessObject=$false
        $script:LockedDesktop = $false
        $script:StorePython = $true
        Assert-True (Get-NativeWorkstationHealth $saved).Healthy 'Working Store Python was rejected solely by its path'
        foreach ($script:PythonVersion in @('Python 3.10.18', 'Python 99999999999.0.1', 'private alias output')) {
            $report = Get-NativeWorkstationHealth $saved
            $pythonCheck = $report.Checks | Where-Object Name -eq 'python'
            Assert-True (-not $report.Healthy -and $pythonCheck.State -eq 'failed' -and
                $pythonCheck.Detail -match '3\.11' -and $pythonCheck.Detail -match 'alias' -and
                $pythonCheck.Detail -notmatch 'private') 'Unusable Python passed or leaked unrecognized output'
        }
        $script:PythonVersion = 'Python 3.15.0rc1'
        $script:BadLogin = $true
        Assert-True (-not (Get-NativeWorkstationHealth $saved).Healthy) 'Broken login task was reported healthy'
        $script:BadLogin = $false
        $script:BadSunshine = $true
        Assert-True (-not (Get-NativeWorkstationHealth $saved).Healthy) 'Selected Sunshine service failure was reported healthy'
        $script:BadSunshine = $false
        $script:BrokenCodex = $true; $script:MissingGo = $true; $script:BrokenPython = $true; $script:BadStorage = $true
        $report = Get-NativeWorkstationHealth $saved
        Assert-True (-not $report.Healthy -and @($report.Checks | Where-Object { $_.State -ne 'ok' }).Count -eq 4) 'Doctor stopped early or lost independent failures'
        $saved.Phase = 'staged'
        Assert-True (-not (Get-NativeWorkstationHealth $saved).Healthy) 'Incomplete setup was reported healthy'
        $minimal = [pscustomobject]@{ Profile = 'agent_windows'; Revision = 'b' * 40; Phase = 'complete' }
        $script:Probes = @(); $script:BrokenCodex = $false
        Assert-True (Get-NativeWorkstationHealth $minimal).Healthy 'Legacy state without optional selections failed'
        Assert-True ($script:Probes.Count -eq 5) 'Unselected providers or runtimes were required'
        Assert-True (@($script:Probes | Where-Object { $_.Command -eq 'C:\fixture\winget.exe' -and $_.Arguments -eq '--version' -and $_.RequireOutput }).Count -eq 1) 'Doctor omitted the WinGet version probe or accepted blank output'
        $script:MissingWinget = $true
        $report = Get-NativeWorkstationHealth $minimal
        $winget = $report.Checks | Where-Object Name -eq 'winget'
        Assert-True (-not $report.Healthy -and $winget.State -eq 'missing' -and $winget.Detail -match 'App Installer') 'Doctor did not explain missing WinGet'
        $script:MissingWinget = $false; $script:BrokenWinget = $true
        $report = Get-NativeWorkstationHealth $minimal
        $winget = $report.Checks | Where-Object Name -eq 'winget'
        Assert-True (-not $report.Healthy -and $winget.State -eq 'failed' -and $winget.Detail -match 'winget --version') 'Doctor did not explain a broken WinGet executable'
        $script:BrokenWinget = $false
        $minimal | Add-Member NoteProperty Node $false
        $minimal | Add-Member NoteProperty AgentTool @('claude')
        $script:Probes = @()
        $report = Get-NativeWorkstationHealth $minimal
        Assert-True ($report.Healthy -and @($report.Checks | Where-Object { $_.Name -in @('codex', 'node', 'npm') }).Count -eq 0) 'Claude-only health required Codex or npm'
        $minimal.AgentTool = @('antigravity')
        $script:Probes = @()
        $report = Get-NativeWorkstationHealth $minimal
        Assert-True ($report.Healthy -and @($report.Checks | Where-Object { $_.Name -in @('claude', 'node', 'npm') }).Count -eq 0 -and
            @($script:Probes | Where-Object { $_.Provider -eq 'antigravity' -and $_.Command -like '*\agy.exe' }).Count -eq 1) 'Antigravity-only health used the wrong executable or selected extra tools'
        $minimal | Add-Member NoteProperty T3CodeDesktop $true
        $minimal | Add-Member NoteProperty Source 'C:\fixture'
        $script:Probes = @()
        $report = Get-NativeWorkstationHealth $minimal
        Assert-True ($report.Healthy -and @($script:Probes | Where-Object {
            $_.Provider -eq 'antigravity' -and $_.Arguments -eq 'acp --help'
        }).Count -eq 1) 'T3 doctor skipped the selected Antigravity ACP check'
        $minimal.AgentTool = @('gh', 'codex')
        $script:MissingNpm = $true
        $report = Get-NativeWorkstationHealth $minimal
        Assert-True (-not $report.Healthy -and @($report.Checks | Where-Object { $_.Name -eq 'npm' -and $_.State -eq 'missing' }).Count -eq 1) 'Implicit npm dependency failure was reported healthy'
    }
    Write-Host 'Native workstation doctor tests passed.'
} finally {
    if ($env:BASALTWATER_HEALTH_FIXTURE_PID -and (Test-Path -LiteralPath $env:BASALTWATER_HEALTH_FIXTURE_PID)) {
        $probeId = [int][IO.File]::ReadAllText($env:BASALTWATER_HEALTH_FIXTURE_PID)
        $owned = Get-Process -Id $probeId -ErrorAction SilentlyContinue
        if ($owned -and $owned.ProcessName -eq 'health fixture') { $owned.Kill(); $owned.WaitForExit() }
    }
    $env:BASALTWATER_HEALTH_FIXTURE_MODE = $savedMode
    $env:BASALTWATER_HEALTH_FIXTURE_PID = $savedPid
    $resolved = [IO.Path]::GetFullPath($temporary)
    $root = [IO.Path]::GetFullPath([IO.Path]::GetTempPath()).TrimEnd('\') + '\'
    if (-not $resolved.StartsWith($root, [StringComparison]::OrdinalIgnoreCase)) { throw 'Unsafe doctor test cleanup path' }
    Remove-Item -LiteralPath $resolved -Recurse -Force
}

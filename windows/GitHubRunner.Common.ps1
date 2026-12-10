<# Shared native Windows runner paths, state and bounded subprocess handling. #>
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

function Get-RunnerBinaryVersion([string]$Application) {
    $assembly = Join-Path $Application 'bin\Runner.Listener.dll'
    if (Test-Path -LiteralPath $assembly -PathType Leaf) {
        return [Reflection.AssemblyName]::GetAssemblyName($assembly).Version.ToString(3)
    }
}

function Get-RunnerRoot {
    return Join-Path $env:LOCALAPPDATA 'Basaltwater\github-runner'
}

function Get-RunnerOwnerSid { return [Security.Principal.WindowsIdentity]::GetCurrent().User.Value }

function Write-RunnerJson([string]$Path, $Value) {
    $temporary = $Path + '.' + [guid]::NewGuid().ToString('N')
    try {
        [IO.File]::WriteAllText($temporary, ($Value | ConvertTo-Json -Depth 10), (New-Object Text.UTF8Encoding($false)))
        Move-Item -LiteralPath $temporary -Destination $Path -Force
    } finally { Remove-Item -LiteralPath $temporary -Force -ErrorAction SilentlyContinue }
}

function Get-RunnerId([string]$Target) {
    $hash = [Security.Cryptography.SHA256]::Create()
    try {
        return ([BitConverter]::ToString($hash.ComputeHash([Text.Encoding]::ASCII.GetBytes(
            $Target.ToLowerInvariant()))).Replace('-', '').ToLowerInvariant()).Substring(0, 16)
    } finally { $hash.Dispose() }
}

function Get-RunnerSetup {
    $state = Get-Content -LiteralPath (Join-Path $env:LOCALAPPDATA 'Basaltwater\wsl-setup.json') -Raw | ConvertFrom-Json
    if ($state.OwnerSid -ne (Get-RunnerOwnerSid) -or
        $state.Phase -ne 'complete' -or $state.Revision -notmatch '^[0-9a-f]{40}$' -or
        $state.Distro -notmatch '^Ubuntu(?:-[0-9]{2}\.[0-9]{2})?$' -or
        $state.LinuxUser -notmatch '^[a-z_][a-z0-9_-]{0,31}$' -or $state.LinuxUser -eq 'root') {
        throw 'Run as the owner of a completed Basaltwater Ubuntu WSL setup'
    }
    return $state
}

function ConvertTo-RunnerWslPath([string]$Path, $Setup) {
    $translated = & wsl.exe --distribution $Setup.Distro --user $Setup.LinuxUser --exec /usr/bin/wslpath -u $Path
    if ($LASTEXITCODE -ne 0 -or -not $translated) { throw 'Could not translate a runner path into WSL' }
    return ($translated | Select-Object -Last 1).Trim()
}

function Invoke-RunnerGate($Setup, [string[]]$Arguments) {
    $entry = '/opt/basaltwater/releases/' + $Setup.Revision + '/windows/runner_gate.py'
    & wsl.exe --distribution $Setup.Distro --user $Setup.LinuxUser --exec /usr/bin/python3 -I $entry @Arguments
    if ($LASTEXITCODE -ne 0) { throw 'GitHub runner identity or configuration check failed' }
}

function Invoke-RunnerProcess([string]$File, [string]$Arguments, [string]$Directory,
                              [hashtable]$Environment = @{}, [int]$TimeoutSeconds = 240) {
    $info = New-Object Diagnostics.ProcessStartInfo
    $info.FileName = $File
    $info.Arguments = $Arguments
    $info.WorkingDirectory = $Directory
    $info.UseShellExecute = $false
    $info.CreateNoWindow = $true
    $info.RedirectStandardOutput = $true
    $info.RedirectStandardError = $true
    foreach ($name in @('GH_TOKEN', 'GITHUB_TOKEN', 'GH_ENTERPRISE_TOKEN', 'GITHUB_ENTERPRISE_TOKEN',
                        'GH_DEBUG', 'RUNNER_TRACKING_ID', 'ACTIONS_RUNNER_INPUT_TOKEN')) {
        $info.EnvironmentVariables.Remove($name)
    }
    foreach ($name in @($info.EnvironmentVariables.Keys)) {
        if ($name.StartsWith('ACTIONS_RUNNER_INPUT_', [StringComparison]::OrdinalIgnoreCase)) {
            $info.EnvironmentVariables.Remove($name)
        }
    }
    foreach ($name in $Environment.Keys) { $info.EnvironmentVariables[$name] = $Environment[$name] }
    $process = New-Object Diagnostics.Process
    $process.StartInfo = $info
    try {
        if (-not $process.Start()) { throw 'Runner process could not start' }
        # Consume and discard vendor output: registration diagnostics can contain tokens.
        $output = $process.StandardOutput.BaseStream.CopyToAsync([IO.Stream]::Null)
        $errors = $process.StandardError.BaseStream.CopyToAsync([IO.Stream]::Null)
        if (-not $process.WaitForExit($TimeoutSeconds * 1000)) {
            & taskkill.exe /PID $process.Id /T /F 2>$null | Out-Null
            throw 'Runner registration timed out; check connectivity and retry with a fresh token'
        }
        if (-not $output.Wait(10000) -or -not $errors.Wait(10000)) { throw 'Runner output did not close' }
        if ($process.ExitCode -ne 0) {
            throw 'Runner configuration failed; check the scope, connectivity and fresh registration token'
        }
    } finally { $process.Dispose() }
}

function Get-RunnerPolicies {
    $instances = Join-Path (Get-RunnerRoot) 'instances'
    if (Test-Path -LiteralPath $instances) {
        $directories = @(Get-ChildItem -LiteralPath $instances -Directory)
        if ($directories.Count -gt 100) { throw 'Too many saved runner instances' }
        foreach ($directory in $directories) {
            if ($directory.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw 'Runner instance must not be a reparse point' }
            if ($directory.Name -notmatch '^[a-f0-9]{16}$') { throw 'Invalid runner instance directory' }
            $path = Join-Path $directory.FullName 'policy.json'
            if (Test-Path -LiteralPath $path) {
                [pscustomobject]@{ Directory = $directory.FullName; Policy = (Get-Content -LiteralPath $path -Raw | ConvertFrom-Json) }
            }
        }
    }
}

function Get-RunnerTaskName([string]$Id) { return 'Basaltwater GitHub runner ' + $Id }

function Import-RunnerJobType {
    if ('Basaltwater.ProcessJob' -as [type]) { return }
    Add-Type -TypeDefinition @'
using System;
using System.ComponentModel;
using System.Runtime.InteropServices;
namespace Basaltwater {
    // A guardian or launcher crash must stop its worker before releasing the slot.
    public sealed class ProcessJob : IDisposable {
        [StructLayout(LayoutKind.Sequential)] struct Basic {
            public long PerProcess, PerJob;
            public uint Flags;
            public UIntPtr MinWorkingSet, MaxWorkingSet;
            public uint ActiveProcesses;
            public UIntPtr Affinity;
            public uint Priority, Scheduling;
        }
        [StructLayout(LayoutKind.Sequential)] struct Io {
            public ulong ReadOps, WriteOps, OtherOps, ReadBytes, WriteBytes, OtherBytes;
        }
        [StructLayout(LayoutKind.Sequential)] struct Extended {
            public Basic Basic;
            public Io Io;
            public UIntPtr ProcessMemory, JobMemory, PeakProcessMemory, PeakJobMemory;
        }
        [StructLayout(LayoutKind.Sequential)] struct Accounting {
            public long UserTime, KernelTime, PeriodUserTime, PeriodKernelTime;
            public uint PageFaults, TotalProcesses, ActiveProcesses, TerminatedProcesses;
        }
        [DllImport("kernel32.dll", CharSet=CharSet.Unicode, SetLastError=true)]
        static extern IntPtr CreateJobObject(IntPtr attributes, string name);
        [DllImport("kernel32.dll", SetLastError=true)]
        static extern bool SetInformationJobObject(IntPtr job, int kind, ref Extended info, uint length);
        [DllImport("kernel32.dll", SetLastError=true)]
        static extern bool AssignProcessToJobObject(IntPtr job, IntPtr process);
        [DllImport("kernel32.dll", SetLastError=true)]
        static extern bool TerminateJobObject(IntPtr job, uint exitCode);
        [DllImport("kernel32.dll", SetLastError=true)]
        static extern bool QueryInformationJobObject(IntPtr job, int kind, out Accounting info, uint length, IntPtr returned);
        [DllImport("kernel32.dll", SetLastError=true, EntryPoint="QueryInformationJobObject")]
        static extern bool QueryProcessIds(IntPtr job, int kind, IntPtr info, uint length, IntPtr returned);
        [DllImport("kernel32.dll", SetLastError=true)]
        static extern IntPtr OpenProcess(uint access, bool inherit, uint processId);
        [DllImport("kernel32.dll", SetLastError=true)]
        static extern bool IsProcessInJob(IntPtr process, IntPtr job, out bool result);
        [DllImport("kernel32.dll", SetLastError=true)]
        static extern uint WaitForSingleObject(IntPtr handle, uint milliseconds);
        [DllImport("kernel32.dll")] static extern IntPtr GetCurrentProcess();
        [DllImport("kernel32.dll", SetLastError=true)]
        static extern bool DuplicateHandle(IntPtr sourceProcess, IntPtr source,
            IntPtr targetProcess, out IntPtr target, uint access, bool inherit, uint options);
        [DllImport("kernel32.dll")] static extern bool CloseHandle(IntPtr handle);
        IntPtr handle;
        public ProcessJob(IntPtr process) : this(process, null) { }
        public ProcessJob(IntPtr process, string name) {
            handle = CreateJobObject(IntPtr.Zero, name);
            int creationError = Marshal.GetLastWin32Error();
            if (name != null && handle != IntPtr.Zero && creationError == 183) {
                Dispose(); throw new Win32Exception(creationError); // Never reuse another job.
            }
            var info = new Extended(); info.Basic.Flags = 0x2000; // KILL_ON_JOB_CLOSE
            if (handle == IntPtr.Zero || !SetInformationJobObject(handle, 9, ref info,
                (uint)Marshal.SizeOf(info)) || !AssignProcessToJobObject(handle, process)) {
                int error = Marshal.GetLastWin32Error(); Dispose(); throw new Win32Exception(error);
            }
        }
        public void Dispose() {
            if (handle != IntPtr.Zero) { CloseHandle(handle); handle = IntPtr.Zero; }
            GC.SuppressFinalize(this);
        }
        public void TerminateAndWait(int timeoutMilliseconds) {
            if (timeoutMilliseconds <= 0) throw new ArgumentOutOfRangeException("timeoutMilliseconds");
            if (handle == IntPtr.Zero) throw new ObjectDisposedException("ProcessJob");
            var timer = System.Diagnostics.Stopwatch.StartNew();
            var processes = new System.Collections.Generic.List<IntPtr>();
            try {
                // ActiveProcesses can reach zero before the process handles
                // become signaled. Retain handles before requesting termination.
                for (int capacity = 64; ; capacity *= 2) {
                    if (capacity > 65536 || timer.ElapsedMilliseconds >= timeoutMilliseconds)
                        throw new TimeoutException("Could not inventory the owned process tree before cleanup");
                    int size = 8 + capacity * IntPtr.Size;
                    IntPtr buffer = Marshal.AllocHGlobal(size);
                    try {
                        if (!QueryProcessIds(handle, 3, buffer, (uint)size, IntPtr.Zero)) {
                            int error = Marshal.GetLastWin32Error();
                            if (error == 234) continue; // ERROR_MORE_DATA: tree grew.
                            throw new Win32Exception(error);
                        }
                        int count = Marshal.ReadInt32(buffer, 4);
                        for (int index = 0; index < count; index++) {
                            uint id = (uint)Marshal.ReadIntPtr(buffer, 8 + index * IntPtr.Size).ToInt64();
                            IntPtr process = OpenProcess(0x101000, false, id); // SYNCHRONIZE | QUERY_LIMITED_INFORMATION
                            if (process == IntPtr.Zero) {
                                int error = Marshal.GetLastWin32Error();
                                if (error == 87) continue; // Process already gone.
                                throw new Win32Exception(error);
                            }
                            bool owned;
                            if (!IsProcessInJob(process, handle, out owned)) {
                                int error = Marshal.GetLastWin32Error(); CloseHandle(process); throw new Win32Exception(error);
                            }
                            if (owned) processes.Add(process); else CloseHandle(process); // PID was reused.
                        }
                    } finally { Marshal.FreeHGlobal(buffer); }
                    break;
                }
                if (!TerminateJobObject(handle, 1)) throw new Win32Exception(Marshal.GetLastWin32Error());
                while (true) {
                    Accounting info;
                    if (!QueryInformationJobObject(handle, 1, out info, (uint)Marshal.SizeOf(typeof(Accounting)), IntPtr.Zero))
                        throw new Win32Exception(Marshal.GetLastWin32Error());
                    if (info.ActiveProcesses == 0) break;
                    if (timer.ElapsedMilliseconds >= timeoutMilliseconds)
                        throw new TimeoutException("Owned process tree did not exit before the cleanup deadline");
                    System.Threading.Thread.Sleep(10);
                }
                foreach (IntPtr process in processes) {
                    long remaining = Math.Max(0, timeoutMilliseconds - timer.ElapsedMilliseconds);
                    uint result = WaitForSingleObject(process, (uint)remaining);
                    if (result == 258) throw new TimeoutException("Owned process did not signal exit before the cleanup deadline");
                    if (result != 0) throw new Win32Exception(Marshal.GetLastWin32Error());
                }
            } finally {
                foreach (IntPtr process in processes) CloseHandle(process);
            }
        }
        public static void KeepSlotUntilExit(IntPtr slot, IntPtr worker) {
            IntPtr duplicate;
            // The worker owns this duplicate until it exits. Even forcible
            // guardian termination cannot free the slot before the worker dies.
            if (!DuplicateHandle(GetCurrentProcess(), slot, worker, out duplicate, 0, false, 2))
                throw new Win32Exception(Marshal.GetLastWin32Error());
        }
        ~ProcessJob() { Dispose(); }
    }
}
'@
}

function Assert-RunnerArguments([string[]]$Repository, [string]$Organization, [string[]]$AllowedUser,
                                [string[]]$Label, [string]$RunnerGroup, [bool]$RegisterWithGh,
                                [string]$RegistrationTokenFile, [bool]$PromptToken) {
    $login = '[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?'
    if (($Repository.Count -eq 0) -eq (-not $Organization)) { throw 'Choose Repository or Organization' }
    if ($Repository.Count -gt 20 -or @($Repository | Sort-Object -Unique).Count -ne $Repository.Count) {
        throw 'Use at most 20 distinct repositories'
    }
    foreach ($repo in $Repository) {
        if ($repo -notmatch ('^' + $login + '/[A-Za-z0-9_.-]{1,100}$') -or $repo.Split('/')[1] -in @('.', '..')) {
            throw 'Repository must be OWNER/REPO on github.com'
        }
    }
    if ($Organization -and $Organization -notmatch ('^' + $login + '$')) { throw 'Invalid organization login' }
    if ($RunnerGroup -and (-not $Organization -or $RunnerGroup.Length -gt 100 -or
        $RunnerGroup.Trim() -ne $RunnerGroup -or $RunnerGroup -match '[\x00-\x1f\x7f]')) { throw 'Invalid organization runner group' }
    if ($AllowedUser.Count -lt 1 -or $AllowedUser.Count -gt 100) { throw 'Specify 1-100 allowed GitHub users' }
    foreach ($user in $AllowedUser) {
        if ($user -notmatch ('^' + $login + '$')) { throw 'Invalid allowed GitHub user' }
    }
    if ($Label.Count -gt 20) { throw 'Use at most 20 runner labels' }
    foreach ($value in $Label) {
        if ($value -notmatch '^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$') { throw 'Invalid runner label' }
    }
    if (([int]$RegisterWithGh + [int][bool]$RegistrationTokenFile + [int]$PromptToken) -gt 1) {
        throw 'Choose RegisterWithGh, RegistrationTokenFile or PromptToken'
    }
    if ($Repository.Count -gt 1 -and ($RegistrationTokenFile -or $PromptToken)) {
        throw 'Use RegisterWithGh for multiple repositories, or register each repository separately'
    }
}

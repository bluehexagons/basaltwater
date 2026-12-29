<# Python contracts that behave differently on Windows. #>
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
$repo = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..\..')).Path
$python = Get-Command python.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
if (-not $python -or $python.Source -like '*\Microsoft\WindowsApps\python.exe') {
    throw 'Install Python 3.11+ and reopen the terminal before running the native suite'
}
# unittest reports on stderr, which PowerShell 5.1 would treat as a failure.
$ErrorActionPreference = 'Continue'
& $python.Source -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)'
if ($LASTEXITCODE -ne 0) { throw 'The native suite requires Python 3.11 or newer' }
Push-Location -LiteralPath $repo
try {
    $failed = @()
    foreach ($check in @(
        @{ Name = 'documentation'; Arguments = @('tests.test_cli_docs', 'tests.test_doc_links') },
        @{ Name = 'agent output capture'; Arguments = @('tests.test_agent_output', '-v') },
        @{ Name = 'documentation search and PR observation'; Arguments = @('tests.test_agent_skill_search', 'tests.test_agent_pr_watch') },
        @{ Name = 'file media'; Arguments = @('discover', '-s', 'windows/tests', '-p', 'test_media_windows.py') }
    )) {
        $arguments = $check.Arguments
        & $python.Source -B -m unittest @arguments
        if ($LASTEXITCODE -ne 0) { $failed += $check.Name }
    }
    if ($failed.Count) { throw "Python checks failed: $($failed -join ', ')" }
} finally { Pop-Location }
Write-Host 'Python checks on native Windows passed.'

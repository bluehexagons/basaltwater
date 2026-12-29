<# Parse every shipped script with the shell that runs this suite. #>
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
$repo = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..\..')).Path
$files = @(Get-Item -LiteralPath (Join-Path $repo 'install.ps1')) +
    @(Get-ChildItem -LiteralPath (Join-Path $repo 'windows') -Recurse -Filter '*.ps1' -File)
if ($files.Count -lt 50) { throw "Found only $($files.Count) PowerShell files" }
$failures = @(foreach ($file in $files) {
    $tokens = $null; $errors = $null
    $null = [Management.Automation.Language.Parser]::ParseFile($file.FullName, [ref]$tokens, [ref]$errors)
    foreach ($failure in $errors) { "$($file.Name):$($failure.Extent.StartLineNumber) $($failure.Message)" }
})
if ($failures.Count) { throw "PowerShell $($PSVersionTable.PSVersion) syntax errors:`n$($failures -join "`n")" }
Write-Host "Parsed $($files.Count) scripts with PowerShell $($PSVersionTable.PSVersion)."

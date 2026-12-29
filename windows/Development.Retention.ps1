<# Explicit removal of finished task records. Nothing here runs automatically:
   receipts, logs and artifacts are the user's evidence. #>
function Get-DevelopmentTreeBytes([string]$Path) {
    # Links are not part of the record, so neither count nor follow them.
    $total = [long]0
    $pending = [Collections.Generic.Stack[string]]::new(); $pending.Push('\\?\' + $Path)
    while ($pending.Count) {
        foreach ($entry in [IO.DirectoryInfo]::new($pending.Pop()).GetFileSystemInfos()) {
            if ($entry.Attributes -band [IO.FileAttributes]::ReparsePoint) { continue }
            if ($entry.Attributes -band [IO.FileAttributes]::Directory) { $pending.Push($entry.FullName) } else { $total += $entry.Length }
        }
    }
    return $total
}

function Remove-RetiredDevelopmentTasks([string]$State) {
    # Also finishes a removal that an earlier command could not complete.
    $remaining = 0
    foreach ($directory in @(Get-ChildItem -LiteralPath $State -Directory -Force -ErrorAction Stop |
            Where-Object { $_.Name -cmatch '\Adevelopment-retired-[0-9a-f]{32}\z' -and -not ($_.Attributes -band [IO.FileAttributes]::ReparsePoint) })) {
        try { Remove-NativeTree $directory.FullName }
        catch [IO.IOException], [UnauthorizedAccessException] { $remaining++ }
    }
    return $remaining
}

function Invoke-DevelopmentPrune([string[]]$Arguments) {
    $usage = 'Usage: develop prune [--older-than DAYS (1-3650)] [--project PATH] [--apply] [--json]'
    $apply = $false; $days = 30; $project = $null; $seen = @{}
    for ($index = 1; $index -lt $Arguments.Count; $index++) {
        $option = $Arguments[$index]
        if ($option -cnotin @('--json','--apply','--older-than','--project') -or $seen.ContainsKey($option)) { throw [ArgumentException]::new($usage) }
        $seen[$option] = $true
        if ($option -eq '--json') { continue }
        if ($option -eq '--apply') { $apply = $true; continue }
        if (++$index -ge $Arguments.Count -or $Arguments[$index] -like '--*') { throw [ArgumentException]::new("Missing value for $option") }
        $value = $Arguments[$index]
        if ($option -eq '--project') {
            try { $project = Resolve-DevelopmentProject $value -AllowMissing }
            catch { throw [ArgumentException]::new($_.Exception.Message, $_.Exception) }
        } else {
            if ($value -cnotmatch '\A[0-9]{1,4}\z' -or [int]$value -lt 1 -or [int]$value -gt 3650) { throw [ArgumentException]::new($usage) }
            $days = [int]$value
        }
    }
    $cutoff = [DateTimeOffset]::UtcNow.AddDays(-$days)
    $result = [ordered]@{ applied = $apply; older_than_days = $days; completed_before = $cutoff.ToString('o'); filters = @{ project = $project }
        tasks = @(); matched = 0; matched_bytes = [long]0; removed = 0; in_use = 0
        kept_recent = 0; kept_unfinished = 0; records_skipped = 0; removal_pending = 0; output_truncated = $false }
    $root = Get-DevelopmentRoot
    $state = Split-Path -Parent $root
    Assert-DevelopmentPath $root
    if (-not (Test-Path -LiteralPath $root)) { return $result }
    $matched = @(foreach ($entry in @(Get-ChildItem -LiteralPath $root -Directory -Force -ErrorAction Stop)) {
        try {
            $saved = Read-DevelopmentSummary $entry
            if ($project -and -not $saved.Project) { throw 'Incomplete development receipt.' }
            if ($project -and $project.TrimEnd('\') -ne $saved.Project.TrimEnd('\')) { continue }
            # Unfinished work blocks setup until someone settles it. Never hide it here.
            $time = $saved.Record.PSObject.Properties['CompletedUtc'].Value
            if (-not $time) { $result.kept_unfinished++; continue }
            if ($time -is [DateTime]) { $time = $time.ToUniversalTime().ToString('o') }
            $completed = ConvertTo-DevelopmentCreationTime $time
            if ($completed -ge $cutoff) { $result.kept_recent++; continue }
            [pscustomobject]@{ task = $saved.Task; state = $saved.State; project = $saved.Project; completed_at = $completed.ToString('o')
                bytes = (Get-DevelopmentTreeBytes $saved.Directory); directory = $saved.Directory }
        } catch { $result.records_skipped++ }
    })
    $result.matched = $matched.Count
    foreach ($task in $matched) { $result.matched_bytes += $task.bytes }
    $result.tasks = @($matched | Sort-Object -Property completed_at, task | Select-Object -First 50)
    $result.output_truncated = $matched.Count -gt 50
    $registered = @{}
    if ($matched.Count) {
        foreach ($task in @(Get-ScheduledTask -TaskPath '\' -ErrorAction Stop)) { $registered[$task.TaskName] = $true }
    }
    $idle = @($matched | Where-Object { -not $registered.ContainsKey('Basaltwater Development ' + $_.task) })
    $result.in_use = $matched.Count - $idle.Count
    if (-not $apply) { return $result }
    if ($idle.Count) {
        try { $admission = [IO.File]::Open((Join-Path $state 'setup.lock'), 'OpenOrCreate', 'ReadWrite', 'None') }
        catch [IO.IOException] {
            $failure = [IO.IOException]::new('Setup, restart or a task submission is using the task store. No record was removed. Retry shortly.', $_.Exception)
            $failure.Data['effect'] = 'none'
            throw $failure
        }
        try {
            # Submissions and setup read every record under this lock, so records
            # leave the store in one step. Windows refuses to move a directory
            # while a guardian or reader has anything inside it open.
            foreach ($task in $idle) {
                try {
                    [IO.Directory]::Move('\\?\' + $task.directory, '\\?\' + (Join-Path $state ('development-retired-' + $task.task)))
                    $result.removed++
                } catch [IO.IOException], [UnauthorizedAccessException] { $result.in_use++ }
            }
        } finally { $admission.Dispose() }
    }
    $result.removal_pending = Remove-RetiredDevelopmentTasks $state
    return $result
}

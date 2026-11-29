function Invoke-WindowsSetupSteps([Collections.Specialized.OrderedDictionary]$Steps, [switch]$Plan) {
    if ($Plan) { Write-Host "`nSetup plan:" }
    $index = 0
    foreach ($step in $Steps.GetEnumerator()) {
        $index++
        $name = $step.Key
        if ($Plan) {
            Write-Host ('  {0:00}. {1}' -f $index, $name)
            & $step.Value
            continue
        }

        # ASCII markers survive Windows PowerShell's console encoding and the
        # output relay used by downloaded and detached setup.
        $fraction = $index / $Steps.Count
        $filled = [int][math]::Floor(20 * $fraction)
        $percent = [int][math]::Floor(100 * $fraction)
        $bar = ('#' * $filled) + ('-' * (20 - $filled))
        Write-Host "`n[$bar] $percent% [$index/$($Steps.Count)] $name"
        $timer = [Diagnostics.Stopwatch]::StartNew()
        try {
            & $step.Value
        } catch {
            $elapsed = $timer.Elapsed.TotalSeconds.ToString('0.0', [Globalization.CultureInfo]::InvariantCulture)
            $summary = ($_.Exception.Message -replace '\s+', ' ').Trim()
            if ($_.Exception.Data['Basaltwater.WindowsRestartRequired']) {
                Write-Host "  [RESTART REQUIRED] $name - $summary (${elapsed}s)"
            } else {
                Write-Host "  [FAILED] Step '$name' failed: $summary (${elapsed}s)"
            }
            throw
        }
        $elapsed = $timer.Elapsed.TotalSeconds.ToString('0.0', [Globalization.CultureInfo]::InvariantCulture)
        Write-Host "  [OK] Step completed in ${elapsed}s"
    }
}

<# Shared link checks and tree removal for Basaltwater-owned directories. #>
function Find-NativeReparsePoint([string]$Path) {
    # Returns the nearest linked entry, or nothing. Read attributes directly:
    # Test-Path plus Get-Item costs about ten times more per ancestor, and
    # development scans repeat this check for every saved task.
    $cursor = $Path
    while ($cursor) {
        try {
            if ([IO.File]::GetAttributes($cursor) -band [IO.FileAttributes]::ReparsePoint) { return $cursor }
        } catch [IO.FileNotFoundException], [IO.DirectoryNotFoundException] {
            # A missing entry cannot redirect. Its existing ancestors still can.
        }
        $cursor = [IO.Path]::GetDirectoryName($cursor)
    }
}

function Remove-NativeTree([string]$Path) {
    # Removes links without following them, and works beyond MAX_PATH.
    $long = '\\?\' + $Path
    try { [IO.Directory]::Delete($long, $true); return }
    catch [IO.IOException], [UnauthorizedAccessException] {
        # .NET refuses read-only files, and 5.1 reports junctions it unlinked.
        # Finish the rest one entry at a time.
        if (-not [IO.Directory]::Exists($long)) { return }
    }
    foreach ($entry in [IO.DirectoryInfo]::new($long).GetFileSystemInfos()) {
        if ($entry.Attributes -band [IO.FileAttributes]::ReparsePoint) { $entry.Delete() }
        elseif ($entry.Attributes -band [IO.FileAttributes]::Directory) { Remove-NativeTree (Join-Path $Path $entry.Name) }
        else {
            if ($entry.Attributes -band [IO.FileAttributes]::ReadOnly) { $entry.Attributes = [IO.FileAttributes]::Normal }
            $entry.Delete()
        }
    }
    [IO.Directory]::Delete($long, $false)
}

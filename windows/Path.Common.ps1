<# Shared ancestor check for paths that must not pass through a link. #>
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

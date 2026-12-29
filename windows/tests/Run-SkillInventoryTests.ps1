<# Native bundle transactions and read-only freshness; all catalogs are disposable. #>
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
function Assert-True([bool]$Value, [string]$Message) { if (-not $Value) { throw $Message } }
function Assert-Throws([scriptblock]$Action, [string]$Pattern) {
    $caught = $null
    try { & $Action | Out-Null } catch { $caught = $_ }
    if (-not $caught -or $caught.Exception.Message -notmatch $Pattern) { throw "Expected $Pattern; received $caught" }
}
$repo = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
. (Join-Path $repo 'windows\AgentWorkstation.Common.ps1')
# The real ACL checks require trusted ancestors even when TEMP is redirected.
$fixtureRoot = [Environment]::GetFolderPath('LocalApplicationData')
$temporary = Join-Path $fixtureRoot ('basaltwater-skills-' + [guid]::NewGuid().ToString('N'))
$savedProfile = $env:USERPROFILE
$writer = ${function:Write-NativeSkillInventory}
try {
    $env:USERPROFILE = Join-Path $temporary 'account'
    $sourceRoot = Join-Path $temporary 'source'
    $source = Join-Path $sourceRoot 'common\agent_skills\basaltwater-example'
    New-Item -ItemType Directory -Path $source, (Join-Path $sourceRoot 'windows') -Force | Out-Null
    Set-Content (Join-Path $sourceRoot 'windows\agent-skills.json') '{"version":1,"skills":["basaltwater-example"]}'
    Set-Content (Join-Path $source 'SKILL.md') "metadata:`n  managed-by: basaltwater"
    Set-Content (Join-Path $source 'guide.md') 'v1'
    $saved = [pscustomobject]@{ Source = $sourceRoot; Revision = 'a' * 40; AgentTool = @('codex') }
    $report = Get-NativeSkillHealth $saved
    Assert-True (-not $report.Healthy -and $report.Checks.Count -eq 3) 'Missing required catalog passed'
    Assert-True ($report.Checks[2].State -eq 'optional' -and -not $report.Checks[2].Required) 'Unselected Antigravity was required'
    Assert-True ($report.Checks[0].State -eq 'incomplete' -and $report.Checks[1].State -eq 'optional') 'Missing catalogs lost selection status'
    foreach ($catalog in @('.agents\skills','.claude\skills')) {
        $destination = Join-Path $env:USERPROFILE "$catalog\basaltwater-example"
        $inventory = Join-Path $destination '.basaltwater-windows-files.json'
        Install-NativeSkill $source $destination
        Assert-True ((Get-NativeSkillComparison $source $destination).State -eq 'current') 'Clean install was not current'
        $before = (Get-FileHash $inventory).Hash
        & {
            function Copy-Item { throw 'Current skill unexpectedly copied a file' }
            function Write-NativeSkillInventory { throw 'Current inventory unexpectedly rewritten' }
            Install-NativeSkill $source $destination
        }
        Assert-True ((Get-FileHash $inventory).Hash -eq $before) 'Idempotent inventory changed'
        foreach ($name in @('.basaltwater-windows-files.json', 'unrecordable name.md')) {
            $invalidSource = Join-Path $source $name
            Set-Content -LiteralPath $invalidSource -Value '{}'
            try {
                $freshDestination = Join-Path $env:USERPROFILE "$catalog\fresh-invalid"
                Assert-Throws { Install-NativeSkill $source $freshDestination } 'Invalid skill inventory resource path'
                Assert-True (-not (Test-Path -LiteralPath $freshDestination)) 'Invalid source created a fresh catalog'
                Assert-Throws { Install-NativeSkill $source $destination -Plan } 'Invalid skill inventory resource path'
                Assert-Throws { Install-NativeSkill $source $destination } 'Invalid skill inventory resource path'
                Assert-True ((Get-FileHash $inventory).Hash -eq $before) 'Invalid source changed the destination checkpoint'
                Assert-True ((Get-NativeSkillComparison $source $destination).State -eq 'unsafe') 'Unrecordable source resource passed comparison'
            } finally { Remove-Item -LiteralPath $invalidSource }
        }
        $record = Get-Content $inventory -Raw | ConvertFrom-Json
        $record.PSObject.Properties.Remove('Complete')
        $record | ConvertTo-Json -Depth 5 | Set-Content $inventory
        Assert-True ((Get-NativeSkillComparison $source $destination).State -eq 'incomplete') 'Legacy inventory claimed verified completion'
        Install-NativeSkill $source $destination

        # Fail after file delivery, before recording completion.
        Set-Content (Join-Path $source 'guide.md') 'interrupted version'
        function Write-NativeSkillInventory([string]$path, [hashtable]$files, [switch]$Complete) {
            if ($Complete) { throw 'completion interruption' }
            & $writer $path $files
        }
        Assert-Throws { Install-NativeSkill $source $destination } 'completion interruption'
        Assert-True ((Get-NativeSkillComparison $source $destination).State -eq 'incomplete') 'Matching bytes promoted unfinished delivery'
        Set-Item Function:\Write-NativeSkillInventory $writer
        & {
            function Copy-Item { throw 'Recovery recopied a delivered skill file' }
            Install-NativeSkill $source $destination
        }
        Set-Content (Join-Path $source 'guide.md') 'v2'
        Assert-True ((Get-NativeSkillComparison $source $destination).State -eq 'different') 'Managed old reference was not different'
        & {
            function Copy-Item($LiteralPath, $Destination, [switch]$Force) {
                if ($LiteralPath -notlike '*\guide.md') { throw 'Unchanged skill file was copied' }
                throw 'file interruption'
            }
            Assert-Throws { Install-NativeSkill $source $destination } 'file interruption'
        }
        Assert-True ((Get-NativeSkillComparison $source $destination).State -eq 'incomplete') 'Copy interruption lost completion state'
        Install-NativeSkill $source $destination
        Remove-Item (Join-Path $destination 'guide.md')
        Assert-True ((Get-NativeSkillComparison $source $destination).State -eq 'incomplete') 'Missing supporting file passed'
        Install-NativeSkill $source $destination
        Set-Content (Join-Path $destination 'guide.md') 'personal edit'
        Assert-True ((Get-NativeSkillComparison $source $destination).State -eq 'personal') 'Edited supporting file was not personal'
        Assert-Throws { Install-NativeSkill $source $destination } 'personal or modified'
        Set-Content (Join-Path $destination 'guide.md') 'v2'
        # Legacy tracked bytecode is retired only when it still matches.
        Set-Content (Join-Path $destination 'old.pyc') 'unchanged cache'
        Set-Content (Join-Path $destination 'edited.pyo') 'old cache'
        $record = Get-Content $inventory -Raw | ConvertFrom-Json
        foreach ($name in @('old.pyc','edited.pyo')) {
            $record.Files | Add-Member NoteProperty $name @((Get-FileHash (Join-Path $destination $name)).Hash)
        }
        $record | ConvertTo-Json -Depth 5 | Set-Content $inventory
        Set-Content (Join-Path $destination 'edited.pyo') 'personal cache'
        New-Item -ItemType Directory -Path (Join-Path $source '__pycache__') -Force | Out-Null
        Set-Content (Join-Path $source '__pycache__\cache.pyc') 'generated'
        Install-NativeSkill $source $destination
        Assert-True (-not (Test-Path (Join-Path $destination 'old.pyc')) -and
            (Get-Content (Join-Path $destination 'edited.pyo')) -eq 'personal cache') 'Stale bytecode cleanup violated ownership'
        Assert-True ((Get-NativeSkillComparison $source $destination).State -eq 'current') 'Generated caches affected freshness'
        $valid = Get-Content $inventory -Raw
        foreach ($bad in @('{', '{"private fixture":', '{"Version":2,"Files":{}}', '{"Version":true,"Files":{}}',
            '[{"Version":1,"Complete":true,"Files":{}}]', '{"Version":1,"Files":{"private fixture":["bad"]}}',
            '{"Version":1,"Files":[]}', '{"Version":1,"Files":null}',
            '{"Version":1,"Complete":"true","Files":{}}',
            '{"Version":1,"Files":{"..\\outside":["bad"]}}',
            '{"Version":1,"Files":{"CON":["bad"]}}', '{"Version":1,"Files":{"guide.md":[null]}}')) {
            Set-Content $inventory $bad
            $check = Get-NativeSkillComparison $source $destination
            Assert-True ($check.State -eq 'unsafe' -and $check.Detail -notmatch 'private fixture') 'Malformed inventory was trusted or exposed'
            if ($catalog -eq '.claude\skills') {
                Assert-True (-not (Get-NativeSkillHealth $saved).Healthy) 'Unsafe optional bundle was ignored'
            }
            Assert-Throws { Install-NativeSkill $source $destination } 'inventory|JSON|Invalid'
        }
        Set-Content $inventory $valid
        $before = (Get-FileHash $inventory).Hash
        $null = Get-NativeSkillComparison $source $destination
        Assert-True ((Get-FileHash $inventory).Hash -eq $before) 'Diagnostic wrote inventory'
        $acl = Get-Acl $destination
        $unsafeAcl = Get-Acl $destination
        $everyone = [Security.Principal.SecurityIdentifier]::new('S-1-1-0')
        $unsafeAcl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new($everyone, 'Write', 'Allow'))
        try {
            Set-Acl $destination $unsafeAcl
            Assert-True ((Get-NativeSkillComparison $source $destination).State -eq 'unsafe') 'Broad write ACL was trusted'
            # One table serves a whole report. Neither a failed walk nor a check of
            # the directory as an ancestor may vouch for it as a destination.
            $checked = @{}
            Assert-Throws { Assert-NativeSkillAccess $destination $checked } 'Unsafe skill write access'
            Assert-True ($checked.Count -eq 0) 'A failed access walk vouched for the entries it had visited'
            Assert-NativeSkillAccess (Join-Path $destination 'guide.md') $checked
            Assert-True ($checked[$destination] -eq 'ancestor') 'Access walk did not record a shared ancestor'
            Assert-Throws { Assert-NativeSkillAccess $destination $checked } 'Unsafe skill write access'
        } finally { Set-Acl $destination $acl }
        Remove-Item $inventory
        Assert-True ((Get-NativeSkillComparison $source $destination).State -eq 'personal') 'Uninventoried bundle was not personal'
        # Equal unowned bytes remain adoptable by explicit setup, as before.
        Install-NativeSkill $source $destination
        Set-Content (Join-Path $source 'guide.md') 'v1'
        Install-NativeSkill $source $destination
    }
    # Missing optional Claude catalog is informational, not a host failure.
    $claude = Join-Path $env:USERPROFILE '.claude'
    $resolved = [IO.Path]::GetFullPath($claude)
    if (-not $resolved.StartsWith([IO.Path]::GetFullPath($temporary) + '\', [StringComparison]::OrdinalIgnoreCase)) { throw 'Unsafe fixture deletion' }
    Remove-Item -LiteralPath $resolved -Recurse -Force
    $report = Get-NativeSkillHealth $saved
    Assert-True ($report.Healthy -and $report.Revision -eq $saved.Revision -and $report.SessionLoaded -eq 'unknown') 'Optional catalog or provenance was wrong'
    Assert-True ($report.Checks[1].State -eq 'optional' -and -not $report.Checks[1].Present) 'Absent optional catalog reported as damaged'
    $saved.AgentTool = @('claude')
    $report = Get-NativeSkillHealth $saved
    Assert-True (-not $report.Healthy -and $report.Checks[1].State -eq 'incomplete') 'Missing selected Claude bundle passed'
    $saved.AgentTool = @('antigravity')
    $report = Get-NativeSkillHealth $saved
    Assert-True (-not $report.Healthy -and $report.Checks[2].Required -and $report.Checks[2].State -eq 'incomplete') 'Missing Antigravity bundle passed'
    $gemini = Join-Path $env:USERPROFILE '.gemini\config\skills\basaltwater-example'
    Install-NativeSkill $source $gemini -Plan
    Assert-True (-not (Test-Path -LiteralPath $gemini)) 'Antigravity plan created the catalog'
    Install-NativeSkill $source $gemini
    Assert-True (Get-NativeSkillHealth $saved).Healthy 'Antigravity bundle was not discovered'
    $junction = Join-Path $temporary 'junction'
    New-Item -ItemType Junction -Path $junction -Target $source | Out-Null
    try { Assert-True ((Get-NativeSkillComparison $source $junction).State -eq 'unsafe') 'Junction was trusted' }
    finally { [IO.Directory]::Delete($junction) }
    foreach ($path in @('relative', 'C:\file:stream', '\\server\share\skill')) {
        Assert-Throws { Assert-NativeSkillPath $path } 'absolute local'
    }

    # Search the real native catalog written by the installer, from a path with spaces.
    $python = (Get-Command python.exe -CommandType Application | Select-Object -First 1).Source
    $nativeCatalog = Join-Path $temporary 'search account\.agents\skills'
    $nativeSkills = @(Get-NativeAgentSkillNames $repo)
    foreach ($name in $nativeSkills) {
        Install-NativeSkill (Join-Path $repo "common\agent_skills\$name") (Join-Path $nativeCatalog $name)
    }
    $search = Join-Path $nativeCatalog 'basaltwater-docs\scripts\search.py'
    $output = & $python -I $search --json --list --limit 20
    Assert-True ($LASTEXITCODE -eq 0) 'Search could not read the delivered native catalog'
    $listing = $output | ConvertFrom-Json
    Assert-True ($listing.coverage_complete -and $listing.total -eq $nativeSkills.Count -and
        @(Compare-Object $nativeSkills @($listing.items.heading)).Count -eq 0) 'Search lost delivered native skills'
    $reference = 'basaltwater-windows-workspace\references\desktop.md'
    $output = & $python -I $search --json --path $reference 'process audio'
    Assert-True ($LASTEXITCODE -eq 0) 'Scoped native search failed'
    $reply = $output | ConvertFrom-Json
    Assert-True ($reply.coverage_complete -and $reply.files -eq 1 -and $reply.items.Count -gt 0 -and
        $reply.items[0].path -eq (Join-Path $nativeCatalog $reference)) 'Scoped native search missed the audio procedure'
    $referenceDir = Split-Path -Parent (Join-Path $nativeCatalog $reference)
    $retained = Join-Path $temporary 'retained references'
    Move-Item -LiteralPath $referenceDir -Destination $retained
    New-Item -ItemType Junction -Path $referenceDir -Target $retained | Out-Null
    try {
        $PSNativeCommandUseErrorActionPreference = $false
        $output = & $python -I $search --json --path $reference 'process audio'
        Assert-True ($LASTEXITCODE -eq 1) 'Search accepted a junction in delivered guidance'
        Assert-True (($output | ConvertFrom-Json).issue -eq 'unavailable') 'Search did not report unavailable guidance'
    } finally {
        [IO.Directory]::Delete($referenceDir)
        Move-Item -LiteralPath $retained -Destination $referenceDir
    }
    $output = & $python -I $search --json --skill windows-workspace -- --no-restart-t3
    Assert-True ($LASTEXITCODE -eq 0) 'Exact flag search failed after restoring the catalog'
    $reply = $output | ConvertFrom-Json
    Assert-True ($reply.coverage_complete -and $reply.total -gt 0 -and
        $reply.items[0].excerpt -cmatch '--no-restart-t3') 'Exact flag search lost the native flag'
    Write-Host 'Native skill inventory, freshness and documentation search tests passed.'
} finally {
    Set-Item Function:\Write-NativeSkillInventory $writer
    $env:USERPROFILE = $savedProfile
    $resolved = [IO.Path]::GetFullPath($temporary)
    $root = [IO.Path]::GetFullPath($fixtureRoot).TrimEnd('\') + '\'
    if (-not $resolved.StartsWith($root, [StringComparison]::OrdinalIgnoreCase)) { throw 'Unsafe skill test cleanup' }
    if (Test-Path $resolved) { Remove-Item -LiteralPath $resolved -Recurse -Force }
}

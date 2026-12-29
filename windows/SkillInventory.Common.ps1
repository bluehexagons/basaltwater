<# Shared native inventory reader and read-only bundle comparison. No provider execution. #>
function Assert-NativeSkillResourcePath([string]$Relative) {
    if ($Relative -notmatch '\A[A-Za-z0-9_.\\-]+\z' -or
        @($Relative -split '\\' | Where-Object {
            $_ -in @('', '.', '..', '.basaltwater-windows-files.json') -or
            $_ -match '\.\z|\A(?:CON|PRN|AUX|NUL|COM[0-9]|LPT[0-9])(?:\.|\z)'
        }).Count) {
        throw "Invalid skill inventory resource path: $Relative"
    }
}

function Read-NativeSkillInventory([string]$Path) {
    Assert-NativeSkillPath $Path
    $files = @{}
    if (-not (Test-Path -LiteralPath $Path)) {
        return [pscustomobject]@{ Present = $false; Complete = $null; Files = $files }
    }
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf) -or (Get-Item -LiteralPath $Path).Length -gt 1MB) {
        throw "Invalid skill inventory: $Path"
    }
    try {
        $json = Get-Content -LiteralPath $Path -Raw -Encoding UTF8 -ErrorAction Stop
        # PowerShell can unwrap a single-element array into a valid-looking object.
        if ($json -notmatch '\A\s*\{') { throw 'Expected an inventory object' }
        $inventory = ConvertFrom-Json -InputObject $json -ErrorAction Stop
    } catch {
        # Parser errors can quote the contents of a damaged or personal file.
        throw "Invalid skill inventory: $Path"
    }
    if (-not $inventory -or -not $inventory.PSObject.Properties['Version'] -or
        ($inventory.Version -isnot [int] -and $inventory.Version -isnot [long]) -or
        $inventory.Version -ne 1) { throw "Unsupported skill inventory: $Path" }
    if (-not $inventory.PSObject.Properties['Files'] -or $inventory.Files -isnot [pscustomobject] -or
        ($inventory.PSObject.Properties['Complete'] -and $inventory.Complete -isnot [bool])) {
        throw "Invalid skill inventory: $Path"
    }
    foreach ($property in $inventory.Files.PSObject.Properties) {
        try { Assert-NativeSkillResourcePath $property.Name }
        catch { throw "Invalid skill inventory resource path in $Path" }
        if (($property.Value -isnot [string] -and $property.Value -isnot [array]) -or
            @($property.Value).Count -eq 0 -or
            @($property.Value | Where-Object { $_ -isnot [string] -or $_ -notmatch '\A[0-9A-Fa-f]{64}\z' }).Count) {
            throw "Invalid skill inventory: $Path"
        }
        $files[$property.Name] = @($property.Value)
    }
    return [pscustomobject]@{ Present = $true; Files = $files;
        Complete = $(if ($inventory.PSObject.Properties['Complete']) { $inventory.Complete } else { $null }) }
}

function Assert-NativeSkillAccess([string]$Path, [hashtable]$Checked) {
    # A read-only report can pass one table for its whole run, so each shared
    # ancestor is read once. Writers omit it and recheck every path.
    Assert-NativeSkillPath $Path
    # Check only named bundle resources and their ancestors, never enumerate a
    # personal catalog. Native ACLs, not POSIX modes, establish write authority.
    $trusted = @([Security.Principal.WindowsIdentity]::GetCurrent().User.Value,
        'S-1-5-18', 'S-1-5-32-544', 'S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464')
    $target = [IO.Path]::GetFullPath($Path)
    $cursor = $target
    $passed = @{}
    while ($cursor) {
        $role = if ($cursor -eq $target) { 'target' } else { 'ancestor' }
        # An earlier walk through this entry also covered everything above it.
        if ($Checked -and $Checked[$cursor] -in @('target', $role)) { break }
        if (Test-Path -LiteralPath $cursor) {
            $acl = Get-Acl -LiteralPath $cursor
            if ($acl.GetOwner([Security.Principal.SecurityIdentifier]).Value -notin $trusted) { throw "Unsafe skill owner: $cursor" }
            foreach ($rule in $acl.GetAccessRules($true, $true, [Security.Principal.SecurityIdentifier])) {
                # Creating a sibling at a drive/profile ancestor does not grant
                # replacement of this existing path. Deletion/ACL rights do.
                $writes = if ($role -eq 'target') {
                    [Security.AccessControl.FileSystemRights]'Write,Delete,DeleteSubdirectoriesAndFiles,ChangePermissions,TakeOwnership'
                } else { [Security.AccessControl.FileSystemRights]'Delete,DeleteSubdirectoriesAndFiles,ChangePermissions,TakeOwnership' }
                if ($rule.AccessControlType -eq 'Allow' -and
                    -not ($rule.PropagationFlags -band [Security.AccessControl.PropagationFlags]::InheritOnly) -and
                    $rule.IdentityReference.Value -notin $trusted -and
                    ($rule.FileSystemRights -band $writes)) {
                    throw "Unsafe skill write access: $cursor"
                }
            }
            $passed[$cursor] = $role
        }
        $cursor = Split-Path -Parent $cursor
    }
    # Record only a complete walk: a failure above must not vouch for these.
    if ($Checked) { foreach ($entry in $passed.Keys) { $Checked[$entry] = $passed[$entry] } }
}

function Get-NativeSkillSourceHashes([string]$Source, [hashtable]$Checked) {
    Assert-NativeSkillAccess $Source $Checked
    $entry = Join-Path $Source 'SKILL.md'
    Assert-NativeSkillAccess $entry $Checked
    if (-not (Test-Path -LiteralPath $entry -PathType Leaf) -or
        (Get-Content -LiteralPath $entry -Raw) -notmatch 'managed-by: basaltwater') { throw 'Invalid managed skill source' }
    $hashes = @{}
    foreach ($item in Get-ChildItem -LiteralPath $Source -Recurse -Force) {
        $relative = $item.FullName.Substring($Source.TrimEnd('\').Length + 1)
        if ($relative -match '(?:\A|\\)__pycache__(?:\\|\z)' -or $item.Extension -in @('.pyc','.pyo')) { continue }
        Assert-NativeSkillResourcePath $relative
        Assert-NativeSkillAccess $item.FullName $Checked
        if (-not $item.PSIsContainer) { $hashes[$relative] = (Get-FileHash -LiteralPath $item.FullName -Algorithm SHA256).Hash }
    }
    return $hashes
}

function Get-NativeSkillComparison([string]$Source, [string]$Destination, [hashtable]$Checked = @{}, [hashtable]$Sources = @{}) {
    # A report shares both tables across catalogs that install the same bundle.
    try {
        Assert-NativeSkillAccess $Destination $Checked
        $inventoryPath = Join-Path $Destination '.basaltwater-windows-files.json'
        Assert-NativeSkillAccess $inventoryPath $Checked
        $inventory = Read-NativeSkillInventory $inventoryPath
        if (-not $Sources.ContainsKey($Source)) { $Sources[$Source] = Get-NativeSkillSourceHashes $Source $Checked }
        $expected = $Sources[$Source]
        $missing = $false; $different = $false; $personal = $false
        foreach ($relative in @(@($expected.Keys) + @($inventory.Files.Keys) | Select-Object -Unique)) {
            $path = Join-Path $Destination $relative
            Assert-NativeSkillAccess $path $Checked
            if (-not (Test-Path -LiteralPath $path -PathType Leaf)) {
                if (Test-Path -LiteralPath $path) { throw 'Expected skill file is a directory' }
                if ($expected.ContainsKey($relative)) { $missing = $true }
                continue
            }
            $digest = (Get-FileHash -LiteralPath $path -Algorithm SHA256).Hash
            if (-not $inventory.Files.ContainsKey($relative) -or $digest -notin $inventory.Files[$relative]) { $personal = $true }
            if (-not $expected.ContainsKey($relative) -or $digest -ne $expected[$relative]) { $different = $true }
        }
        if (-not $inventory.Present -and (Test-Path -LiteralPath $Destination)) { $personal = $true }
        $state = if ($personal) { 'personal' } elseif ($inventory.Complete -ne $true -or $missing) { 'incomplete' } elseif ($different) { 'different' } else { 'current' }
        return [pscustomobject]@{ State = $state; Present = (Test-Path -LiteralPath $Destination);
            Completion = $inventory.Complete; Detail = $(if ($null -eq $inventory.Complete) { 'Completion unknown (legacy or absent inventory).' } else { 'Compared known entrypoint and supporting resources.' }) }
    } catch { return [pscustomobject]@{ State = 'unsafe'; Present = $null; Completion = $null; Detail = $_.Exception.Message } }
}

function Get-NativeSkillCatalogs([string[]]$AgentTool) {
    return [ordered]@{
        '.agents\skills' = $true
        '.claude\skills' = 'claude' -in $AgentTool
        '.gemini\config\skills' = 'antigravity' -in $AgentTool
    }
}

function Get-NativeSkillHealth($Saved) {
    Assert-NativeSkillAccess $Saved.Source
    Assert-NativeSkillAccess (Join-Path $Saved.Source 'windows\agent-skills.json')
    $names = @(Get-NativeAgentSkillNames $Saved.Source)
    $tools = if ($Saved.PSObject.Properties['AgentTool']) { $Saved.AgentTool } else { @() }
    $catalogs = Get-NativeSkillCatalogs $tools
    $checked = @{}; $sources = @{}
    $checks = @(foreach ($catalog in $catalogs.Keys) {
        $required = $catalogs[$catalog]
        foreach ($name in $names) {
            $destination = Join-Path $env:USERPROFILE "$catalog\$name"
            $result = Get-NativeSkillComparison (Join-Path $Saved.Source "common\agent_skills\$name") $destination $checked $sources
            if (-not $required -and $result.Present -eq $false) {
                $result.State = 'optional'
                $result.Detail = 'The provider is unselected. This bundle is absent.'
            }
            [pscustomobject]@{ Name = $name; Catalog = $catalog; Required = [bool]$required; Path = $destination;
                State = $result.State; Present = $result.Present; Completion = $result.Completion; Detail = $result.Detail }
        }
    })
    [pscustomobject]@{ Schema = 1; Platform = 'windows'; Source = $Saved.Source; Revision = $Saved.Revision;
        SessionLoaded = 'unknown'; Healthy = @($checks | Where-Object {
            $_.State -notin @('current', 'optional')
        }).Count -eq 0; Checks = $checks }
}

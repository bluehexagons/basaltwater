---
name: basaltwater-shared-assets
description: Handle SMB or SSHFS asset shares and Git LFS in a Basaltwater agent VM.
metadata:
  managed-by: basaltwater
---

# Shared assets and Git LFS

Identify the filesystem for the asset or checkout. Check LFS in the repository
when relevant. Keep paths private.

```bash
findmnt --target PATH --output TARGET,FSTYPE
git lfs version
git lfs status
```

## SMB and SSHFS

Use shares for source assets, deliberate transfer and archives. Keep Git
metadata, active worktrees, caches, builds, databases and service state on
local ext4 or XFS. Copy inputs locally when a workflow depends on locking,
case, executable bits, symlinks or file notifications.

Confirm the destination and ownership before writing. For a completed export,
copy to a temporary sibling, verify the copy and checksum, then rename it.
Avoid clobbering another job's output. Reconfiguring mounts or deleting shared
content needs an explicit request.

## Git LFS

Use the repository's HTTPS LFS endpoint and normal pull, checkout and authorized
push workflow. Keep the LFS cache local. Avoid share-backed `file://` remotes.

For a managed self-hosted origin check the [credential and CA setup](https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/git-access.md#self-hosted-https-and-git-lfs).
Standard Git and LFS share origin credentials. Keep TLS verification enabled.
Mount options, credential files, URL-scoped config and `git lfs env` can
expose private details. Keep them out of reports.

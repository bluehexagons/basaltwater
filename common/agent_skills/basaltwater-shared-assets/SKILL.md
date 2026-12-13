---
name: basaltwater-shared-assets
description: Transfer SMB or SSHFS assets and use Git LFS on an agent VM.
metadata:
  managed-by: basaltwater
---

# Shared assets and Git LFS

Check `findmnt --target PATH --output TARGET,FSTYPE`. Keep paths, mount
options, URL configuration and `git lfs env` private.

## SMB and SSHFS

Use shares for sources, transfers and archives. Keep worktrees, Git metadata,
caches, builds, databases and services on local ext4 or XFS. Stage locally
when locking, case, permissions, symlinks or notifications matter.

Confirm destination and owner. Copy to a temporary sibling, verify checksum
and rename without clobbering another job. Mount changes and shared deletion
need explicit requests.

## Git LFS

Check `git lfs version` and `git lfs status`. Use the HTTPS origin with
[credentials and trusted CA](https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/git-access.md#self-hosted-https-and-git-lfs).
Keep TLS verification and the local cache. Use normal pulls, checkout and
authorized pushes. Avoid share-backed `file://` remotes.

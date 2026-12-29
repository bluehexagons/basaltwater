# Backups

Use `--backup SOURCE DESTINATION INTERVAL` to copy a directory on a schedule.
Add `keep=N` to keep dated restore points, so an unwanted change or deletion
can be undone.

```bash
basaltw setup server_dev 192.168.0.41 agent \
  --backup /home/agent/repos /srv/backups/repos daily keep=14 git=include \
  --backup /srv/gogs /srv/backups/gogs daily
```

| Declaration | Result |
| --- | --- |
| With `keep=N` | A new dated copy on each run. The oldest beyond `N` are deleted. |
| Without `keep=N` | One mirror. Changes and deletions reach it on the next run. |
| With `git=include` | `.git` directories are copied. **They are skipped otherwise**, which leaves out commits that were never pushed. |

Intervals are `hourly`, `daily`, `weekly`, `biweekly`, `monthly` and
`bimonthly`. The destination can be a local directory, a mounted disk or a
network mount. A missing mount stops that backup and leaves the others running.

A copy on the same machine does not protect against losing the machine. Add a
second `--backup` of the same source to a network mount as well. Leave out
`keep=N` when that mount has no hard links, as with most SMB shares. **Do not
mirror the restore points themselves**: a mirror stores every dated copy in full
and skips `.git`.

Setup creates missing directories above the destination. They belong to the
owner of the directory that holds them, which is root below `/srv` or `/mnt`.
Choose a destination outside the login user's own directories, where that user
could move or replace it.

## Restore points

Each restore point is an ordinary directory named by its UTC time:

```text
/srv/backups/repos/2026-01-14T020013Z/
/srv/backups/repos/2026-01-15T020009Z/
```

Only root can open them, so a program that runs as the login user cannot delete
them by mistake. List them and copy files back with `sudo`:

```bash
sudo ls /srv/backups/repos
sudo rsync -a /srv/backups/repos/2026-01-14T020013Z/website/ ~/repos/website/
```

- Unchanged files take no extra space. They are hard links shared between
  restore points, so **copy a file out before editing it**. An edit in place
  changes every restore point that shares the file.
- A directory with a dated name is complete. Interrupted copies have names that
  start with `.incomplete-`, and the next run reuses their files.
- If the disk fills up, lower `keep=N`. The next run deletes the extra restore
  points before it copies.
- Files keep their owner and permissions. Each run closes the destination itself
  to other accounts, except on network shares that set their own permissions.

The destination must be an empty directory used only for this backup, on a
filesystem with hard links such as ext4, XFS or Btrfs. To change an existing
mirror to restore points, choose a new destination, then delete the mirror once
the first restore point is complete. A mirror refuses to run in a directory of
restore points because it would delete them.

`--scrub` cannot cover restore points: it would report every deleted one as
missing files. Use it on the source, or put the backup on a Btrfs disk to have
its checksums detect damage.

## Mirrors and parity

```bash
  --backup /srv/gogs /srv/backups/gogs daily \
  --scrub /srv/backups/gogs /srv/parity/gogs 10% weekly
```

A mirror has the permissions of the source directory itself. Files that were
private only because of a directory above it, such as a home directory, can
become readable to other accounts. Restrict a directory above the mirror, for
example with `sudo chmod 750 /srv/backups`.

Parity can repair a damaged file and does not replace a second copy. Store it on
a different disk when possible.

Open scrub findings do not pause the entire backup. A mirror leaves the affected
paths unchanged, and a restore point takes them from the previous one, with a
completion warning. If the findings report is unavailable, a mirror only adds
new files and no restore points are deleted until a later run can read it.

## Additional VM storage

When a VM is provisioned on Proxmox, attach and mount a named data disk before
using it as a backup destination:

```bash
basaltw setup server_dev 192.168.0.41 agent \
  --provision-on pve1 --memory 2G --cores 2 \
  --storage root local-lvm 32G \
  --disk-ssd root --disk-discard root --disk-backup root \
  --storage backup-data bulk-lvm 256G \
  --storage-mount backup-data /srv/backups ext4 empty \
  --no-disk-ssd backup-data --disk-discard backup-data --disk-backup backup-data \
  --backup /srv/agent-workspace /srv/backups/agent-workspace daily keep=14 git=include
```

The mount declaration is fail-closed: setup will not silently write to the
root filesystem if the expected device is absent. The destination remains a
normal path, so the same backup declaration also works with a separately
managed mount, a local disk, or a future storage provider. The disk backup flag
controls whether Proxmox includes the data disk in a VM-level backup; it does
not schedule the file-level copy declared by `--backup`.

VM disk identities in `/var/lib/basaltwater/vm-storage.json` are checkpointed
after each completed cache or mount, retaining prior identities if a later
resource fails. Incomplete or malformed state cannot authorize fresh storage
initialization. Disk state, mounted filesystem markers, and managed swap state
are read as bounded regular files; symlinks, special files, and files over 1 MiB
are refused. Preserve failed state and restore a verified backup after reviewing
device identities before retrying setup.

## Consistency and recovery limits

For HomeBox, use [`basaltw homebox backup`](../services/homebox.md#backup-and-restore).
It stops the application and captures SQLite, attachments, secrets, and the
matching executable together. Mirror completed archives off-host with
`--backup`; do not mirror its live data directory as a recovery snapshot.

These are file-level copies. Do not assume that copying a live database
produces a transactionally consistent backup. For Gogs or another Git service,
use its application-level export or a coordinated stop/snapshot procedure for
recovery-grade backups; use `--backup` for repositories, LFS objects, static
configuration, and other ordinary files. A repository copied during a commit
can hold an incomplete object. Check a restored one with `git fsck`.

Inspect operations with:

```bash
sudo systemctl status storage-ops.timer
sudo systemctl start storage-ops.service
sudo journalctl -u storage-ops.service -n 200 --no-pager
```

See [Storage operations](storage-operations.md) for scheduling, parity,
locks, mount checks, and troubleshooting.

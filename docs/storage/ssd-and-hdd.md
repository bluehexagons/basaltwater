# Use an SSD and a hard drive in one VM

Keep Debian, databases and active work on the SSD. Give the hard drive large
files, archives and backups. A small SSD cache in front of the hard drive makes
it usable for repositories and tool downloads too.

The examples use `local-lvm` on SSD and `bulk-lvm` on a hard drive.

## Create a VM with a cached hard drive

```bash
basaltw setup agent_vm 192.168.20.50 agent \
  --provision-on pve1 --memory 8G --cores 4 \
  --storage root local-lvm 64G --disk-ssd root \
  --storage bulk bulk-lvm 1T \
  --storage bulk-cache local-lvm 64G --disk-ssd bulk-cache \
  --storage-cache bulk bulk-cache \
  --storage-mount bulk /srv/bulk \
  --storage-use bulk \
  --backup /home/agent/repos /srv/bulk/backups/repos daily keep=14 git=include
```

- `--disk-ssd` tells the guest which disks are fast. Leave it off the hard drive.
- The default `writethrough` cache speeds up repeated reads. Losing the SSD
  costs speed and no data.
- The cached disk needs both of its virtual disks to mount. Keep both in Proxmox
  backups.
- Omit `bulk-cache` and `--storage-cache` when the disk only holds archives.
- `--storage-use` moves tool downloads and test captures to the hard drive, as
  described below.
- The backup keeps 14 dated copies of the repositories, including Git history.
  It reports a failure until `/home/agent/repos` exists, so clone a repository
  there or create the directory first.
  It protects against mistakes inside the VM. [Copy it to another
  machine](backups.md) as well.

## Keep downloads and captures on the hard drive

`--storage-use NAME [caches] [artifacts]` stores these directories on the data
disk. Their paths stay the same, so tools need no configuration.

| Use | Directories |
| --- | --- |
| `caches` | Playwright browsers (`~/.cache/ms-playwright`), `~/.npm`, Go modules (`~/go/pkg`), rootless Podman storage (`~/.local/share/containers`) |
| `artifacts` | Browser test results, screenshots, recordings and other evidence under `~/.local/state/basaltwater` and `~/.local/share/basaltwater`, plus artifacts and logs on a build host |

Without a use, a disk takes `artifacts`, and `caches` as well when it has an SSD
cache. Caches hold many small files, so they are slow on a hard drive alone. To
split them, name each disk: `--storage-use bulk artifacts --storage-use fast caches`.

Go build results stay on the root disk because compilers rewrite them all the
time. The uv and pnpm caches stay because they share files with projects through
hard links.

Setup also creates a private directory for the login user, such as
`/srv/bulk/agent`. Use it for datasets, media and disk images.
`basaltw agent context` shows it to agents.

For an existing VM, add the option to the saved setup:

```bash
basaltw patch 192.168.20.50 --storage-use bulk
```

Setup moves existing files. It leaves a directory on the root disk and says why
when a program is using it, the files do not fit, or it already holds Podman
images. Stop the program or run `podman system reset`, which deletes all
containers, images and volumes of that user, then run setup again.

`--no-storage-use` returns the directories to the root disk. They start empty
there. The earlier files stay on the data disk below `.basaltwater`, and setup
prints each location. Do this before renaming the login user.

## Add a cache to an existing VM

Run setup for the saved VM with the new cache disk. The data stays mounted.

```bash
basaltw setup agent_vm 192.168.20.50 agent --provision-on pve1 \
  --storage bulk-cache local-lvm 64G --disk-ssd bulk-cache \
  --storage-cache bulk bulk-cache
```

`basaltw cmd NAME` prints the saved setup command if other options must be
repeated.

The data disk needs an LVM volume, which setup gives every new data disk. Disks
set up by earlier releases hold a plain partition. Setup reports this before it
attaches anything. For those, add a second hard drive disk together with its
cache, then copy the data:

```bash
basaltw setup agent_vm 192.168.20.50 agent --provision-on pve1 \
  --storage media bulk-lvm 1T \
  --storage media-cache local-lvm 64G --disk-ssd media-cache \
  --storage-cache media media-cache \
  --storage-mount media /srv/media
```

## Remove or resize a cache

```bash
basaltw setup agent_vm 192.168.20.50 agent --provision-on pve1 \
  --no-storage-cache bulk
```

Setup writes back any pending data and detaches the cache while the data disk
stays mounted. The cache disk is then blank and still attached to the VM. Detach
the disk with serial `bw-bulk-cache` in Proxmox to reclaim its space. To change
the cache size, remove the cache, delete its old disk, then add a new one.

## Check whether the cache helps

`basaltw health HOST` shows how many reads the SSD served and how full the cache
is. The counters restart at every boot, so check after normal work. A full cache
with few SSD reads is too small for the files in use. A nearly empty cache can be
smaller.

Reading the counters needs root. Add `-u root` when the login user has no
passwordless sudo.

## Compress a Btrfs data disk

Btrfs can compress text, logs and source trees, which also reduces hard drive
reads:

```bash
--storage-mount archive /srv/archive btrfs compress=zstd
```

`compress=zstd:LEVEL` accepts levels 1 to 15 and defaults to 3. Choose it when
you add the disk. Btrfs skips files that do not compress well, such as media.

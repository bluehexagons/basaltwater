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
  --storage-mount bulk /srv/bulk
```

- `--disk-ssd` tells the guest which disks are fast. Leave it off the hard drive.
- The default `writethrough` cache speeds up repeated reads. Losing the SSD
  costs speed and no data.
- The cached disk needs both of its virtual disks to mount. Keep both in Proxmox
  backups.
- Omit `bulk-cache` and `--storage-cache` when the disk only holds archives.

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

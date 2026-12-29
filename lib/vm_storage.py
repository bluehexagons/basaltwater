"""Shared models and stable identities for provisioned VM data storage."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from lib.config import SetupConfig


_UNIT_TO_KIB = {
    "K": 1,
    "M": 1024,
    "G": 1024 * 1024,
    "T": 1024 * 1024 * 1024,
}


@dataclass(frozen=True)
class VMDataDisk:
    """A validated, provider-backed non-root VM disk declaration."""

    name: str
    pool: str
    size: str

    @property
    def serial(self) -> str:
        return storage_disk_serial(self.name)


@dataclass(frozen=True)
class VMDiskHardware:
    """Effective Proxmox hardware hints for one logical VM disk."""

    name: str
    discard: bool
    ssd: bool
    backup: bool = True


@dataclass(frozen=True)
class VMStorageMount:
    """A validated guest mount declaration for one named VM data disk."""

    name: str
    path: str
    filesystem: str = "ext4"
    policy: str = "empty"
    compression: str = ""


@dataclass(frozen=True)
class VMStorageCache:
    """A validated LVM cache relationship between two named VM disks."""

    data_name: str
    cache_name: str
    mode: str = "writethrough"


def storage_size_kib(value: str) -> int:
    """Convert a validated binary-size declaration to KiB."""

    return int(value[:-1]) * _UNIT_TO_KIB[value[-1].upper()]


def storage_disk_serial(name: str) -> str:
    """Return the stable serial reported by Proxmox to the guest.

    Proxmox limits drive serials to 20 bytes. Validation limits logical names
    so the ``bw-`` prefix plus the complete name always fits without a lossy
    truncation or hash collision.
    """

    return f"bw-{name}"


def storage_disk_serials(name: str) -> tuple[str, str]:
    """Recognize current and retained recent-install identities, never relabel."""

    return storage_disk_serial(name), f"it-{name}"


def data_disks(config: SetupConfig) -> list[VMDataDisk]:
    """Return non-root, non-template storage declarations in CLI order."""

    result: list[VMDataDisk] = []
    for spec in config.container_storage or []:
        if len(spec) == 3 and spec[0] not in {"root", "template"}:
            result.append(VMDataDisk(spec[0], spec[1], spec[2]))
    return result


def disk_hardware(config: SetupConfig) -> dict[str, VMDiskHardware]:
    """Return VM-wide disk defaults merged with per-device overrides."""

    default_discard = bool(getattr(config, "vm_disk_discard", True))
    default_ssd = bool(getattr(config, "vm_disk_ssd", False))
    default_backup = bool(getattr(config, "vm_disk_backup", True))
    settings = {
        name: VMDiskHardware(name, default_discard, default_ssd, default_backup)
        for name in ["root", *(disk.name for disk in data_disks(config))]
    }
    for spec in getattr(config, "vm_disk_settings", None) or []:
        if len(spec) < 2 or spec[0] not in settings:
            continue
        current = settings[spec[0]]
        discard = current.discard
        ssd = current.ssd
        backup = current.backup
        for option in spec[1:]:
            setting, separator, enabled = option.partition("=")
            if not separator or enabled not in {"on", "off"}:
                continue
            if setting == "discard":
                discard = enabled == "on"
            elif setting == "ssd":
                ssd = enabled == "on"
            elif setting == "backup":
                backup = enabled == "on"
        settings[spec[0]] = VMDiskHardware(spec[0], discard, ssd, backup)

    # Swap contains no durable guest data. Excluding it also prevents restore
    # jobs from spending time and backup space on an unusable memory snapshot.
    from lib.swap_config import swap_device_disk_names

    for name in swap_device_disk_names(config):
        current = settings[name]
        settings[name] = VMDiskHardware(name, current.discard, current.ssd, False)
    return settings


def parse_storage_mount(spec: Sequence[str]) -> VMStorageMount:
    """Read NAME PATH [ext4|xfs|btrfs] [empty] [compress=zstd[:LEVEL]]."""

    positional = [value for value in spec if not value.startswith("compress=")]
    options = [value.partition("=")[2] for value in spec if value.startswith("compress=")]
    if not 2 <= len(positional) <= 4 or len(options) > 1:
        raise ValueError(
            "--storage-mount requires NAME PATH [ext4|xfs|btrfs] [empty] [compress=zstd[:LEVEL]]"
        )
    mount = VMStorageMount(*positional, compression=options[0] if options else "")
    if mount.filesystem not in {"ext4", "xfs", "btrfs"}:
        raise ValueError("--storage-mount filesystem must be ext4, xfs, or btrfs")
    if mount.policy != "empty":
        raise ValueError(
            "--storage-mount currently supports only the empty policy; "
            "populated-path migration is not implemented"
        )
    if options:
        if mount.filesystem != "btrfs":
            raise ValueError("--storage-mount compress= requires btrfs")
        if not re.fullmatch(r"zstd(:([1-9]|1[0-5]))?", mount.compression):
            raise ValueError("--storage-mount accepts compress=zstd or compress=zstd:LEVEL from 1 to 15")
    return mount


def storage_mounts(config: SetupConfig) -> list[VMStorageMount]:
    """Return normalized mount declarations in CLI order."""

    return [parse_storage_mount(spec) for spec in config.storage_mounts or []]


def storage_caches(config: SetupConfig) -> list[VMStorageCache]:
    """Return normalized VM block-cache declarations in CLI order."""

    result: list[VMStorageCache] = []
    for spec in config.storage_caches or []:
        if len(spec) < 2:
            continue
        result.append(
            VMStorageCache(
                data_name=spec[0],
                cache_name=spec[1],
                mode=spec[2] if len(spec) >= 3 else "writethrough",
            )
        )
    return result


STORAGE_USES = ("caches", "artifacts")
# Data disks keep the directories they supply below this path. In a mount list,
# such an entry repeats a disk that is already listed at its own mount point.
PLACED_ROOT = "/.basaltwater/"


def storage_uses(config: SetupConfig) -> dict[str, VMStorageMount]:
    """Return the data mount that holds each selected use.

    A disk named without a use holds artifacts, and caches too when an SSD
    cache keeps their many small files quick to read.
    """

    if not config.storage_uses:
        return {}
    if (config.username == "root" or config.machine_type != "vm"
            or config.system_type in {"server_proxmox", "server_wsl", "agent_cachyos",
                                      "custom_steps", "server_github_runner"}):
        raise ValueError("--storage-use requires a managed Debian VM with a non-root user")
    mounts = {mount.name: mount for mount in storage_mounts(config)}
    cached = {cache.data_name for cache in storage_caches(config)}
    result: dict[str, VMStorageMount] = {}
    for name, *uses in config.storage_uses:
        mount = mounts.get(name)
        if mount is None:
            raise ValueError(f"--storage-use {name} requires a matching --storage-mount")
        if mount.path == "/home":
            raise ValueError("--storage-use requires a data mount separate from /home")
        for use in uses or (STORAGE_USES if name in cached else ("artifacts",)):
            if use not in STORAGE_USES:
                raise ValueError(f"--storage-use accepts {' and '.join(STORAGE_USES)}, not '{use}'")
            if use in result:
                raise ValueError(f"--storage-use names {use} more than once")
            result[use] = mount
    return result


def has_home_mount(config: SetupConfig) -> bool:
    """Return whether provisioning will mount a dedicated filesystem at /home."""

    return any(mount.path == "/home" for mount in storage_mounts(config))

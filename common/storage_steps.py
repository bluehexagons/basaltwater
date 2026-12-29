"""Fail-closed guest filesystem setup for managed VM data disks."""

from __future__ import annotations

import json
import os
import re
import shlex
import stat
import time
from typing import Any

from lib.atomic_io import read_json_file, read_regular_file, write_json_atomic, write_text_atomic
from lib.command_results import command_error
from lib.config import SetupConfig
from lib.remote_utils import is_dry_run, missing_packages, run
from lib.validation import validate_filesystem_path, validate_vm_storage_name
from lib.vm_storage import (
    VMStorageCache,
    VMStorageMount,
    data_disks,
    storage_caches,
    storage_mounts,
    storage_size_kib,
    storage_disk_serials,
)


STORAGE_STATE_FILE = "/var/lib/basaltwater/vm-storage.json"
STORAGE_MARKER = ".basaltwater-storage.json"
STORAGE_SCHEMA_VERSION = 2
# After 60-persistent-storage.rules, so other rules cannot select a scheduler later.
_HARD_DRIVE_RULE = "/etc/udev/rules.d/90-basaltwater-hard-drives.rules"
# Covers the 1 MiB partition start plus GPT and alignment rounding.
PARTITION_SIZE_TOLERANCE_BYTES = 2 * 1024 * 1024


class _MissingDeclaredDisk(RuntimeError):
    """A managed hot-added disk is not visible in the guest yet."""


def _load_storage_state() -> dict[str, Any]:
    """Read retained identities; corrupt state must never authorize new storage."""

    _reject_symlinked_mount_path(STORAGE_STATE_FILE)
    try:
        state = read_json_file(STORAGE_STATE_FILE)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise RuntimeError("Could not read managed VM storage state") from exc
    if not isinstance(state, dict) or type(state.get("schema_version")) is not int or state["schema_version"] not in {1, 2}:
        raise RuntimeError("Invalid managed VM storage schema")
    for key, identity in (("mounts", "name"), ("caches", "data_name")):
        records = state.get(key, [] if key == "caches" and state["schema_version"] == 1 else None)
        if not isinstance(records, list):
            raise RuntimeError(f"Invalid managed VM storage {key}")
        seen: set[str] = set()
        for record in records:
            try:
                name = validate_vm_storage_name(record[identity])
            except (ValueError, TypeError, KeyError) as exc:
                raise RuntimeError(f"Invalid managed VM storage {key} identity") from exc
            if name in seen:
                raise RuntimeError(f"Duplicate managed VM storage identity: {name}")
            seen.add(name)
            if key == "mounts" and (
                record.get("serial") not in storage_disk_serials(name)
                or not isinstance(record.get("uuid"), str)
                or not re.fullmatch(r"[A-Fa-f0-9-]{8,64}", record["uuid"])
            ):
                raise RuntimeError(f"Invalid recorded VM storage identity: {name}")
    return state


def _write_storage_state(mounts: list[dict[str, Any]], caches: list[dict[str, Any]]) -> None:
    """Checkpoint disk identities after each successful resource preparation."""
    write_json_atomic(
        STORAGE_STATE_FILE,
        {"schema_version": STORAGE_SCHEMA_VERSION, "mounts": mounts, "caches": caches},
        mode=0o600,
        sort_keys=True,
    )


def _run_capture(command: str, *, check: bool = True):
    return run(command, check=check, capture_output=True)


def _lsblk() -> list[dict[str, Any]]:
    result = _run_capture(
        "lsblk --json --bytes --paths "
        "--output NAME,PATH,TYPE,SIZE,SERIAL,FSTYPE,PTTYPE,MOUNTPOINTS,UUID"
    )
    try:
        payload = json.loads(result.stdout or "{}")
    except json.JSONDecodeError as exc:
        raise RuntimeError("lsblk returned invalid JSON while inspecting VM storage") from exc
    devices = payload.get("blockdevices")
    if not isinstance(devices, list):
        raise RuntimeError("lsblk did not return a block-device list")
    return [device for device in devices if isinstance(device, dict)]


def _device_path(device: dict[str, Any]) -> str:
    value = device.get("path") or device.get("name")
    if not isinstance(value, str) or not value.startswith("/dev/"):
        raise RuntimeError("lsblk returned an unsafe block-device path")
    return value


def _walk_block_devices(devices: list[dict[str, Any]]):
    """Yield lsblk records recursively, including LVM mapper children."""

    for device in devices:
        yield device
        children = device.get("children") or []
        if isinstance(children, list):
            yield from _walk_block_devices(
                [child for child in children if isinstance(child, dict)]
            )


def _find_device_by_path(device_path: str) -> dict[str, Any] | None:
    """Return one lsblk record for an exact safe device path."""

    matches = []
    for device in _walk_block_devices(_lsblk()):
        value = device.get("path") or device.get("name")
        if value == device_path:
            matches.append(device)
    # lsblk repeats a shared mapper under each of its backing devices.
    if matches and any(device != matches[0] for device in matches[1:]):
        raise RuntimeError(f"lsblk returned conflicting device paths: {device_path}")
    return matches[0] if matches else None


def _has_mountpoint(device: dict[str, Any]) -> bool:
    value = device.get("mountpoints")
    if isinstance(value, list):
        return any(isinstance(item, str) and item for item in value)
    return isinstance(value, str) and bool(value)


def _find_declared_disk(serial: str, expected_size: str) -> dict[str, Any]:
    # Both generations may coexist, but never for the same logical disk.
    serials = storage_disk_serials(serial[3:]) if serial.startswith(("bw-", "it-")) else (serial,)
    matches = [
        device
        for device in _lsblk()
        if device.get("type") == "disk" and device.get("serial") in serials
    ]
    if not matches:
        raise _MissingDeclaredDisk(
            f"Expected exactly one VM data disk with serial {serial!r}; found 0"
        )
    if len(matches) != 1:
        raise RuntimeError(
            f"Expected exactly one VM data disk with serial {serial!r}; found {len(matches)}"
        )
    disk = matches[0]
    try:
        actual_bytes = int(disk.get("size"))
    except (TypeError, ValueError) as exc:
        raise RuntimeError(f"VM data disk {serial!r} did not report a valid size") from exc
    expected_bytes = storage_size_kib(expected_size) * 1024
    if actual_bytes < expected_bytes:
        raise RuntimeError(
            f"VM data disk {serial!r} is smaller than declared: "
            f"{actual_bytes} bytes < {expected_bytes} bytes"
        )
    return disk


def _wait_for_declared_disk(
    serial: str,
    expected_size: str,
    *,
    attempts: int = 10,
) -> dict[str, Any]:
    """Wait briefly for a newly hot-added managed disk to reach the guest."""

    last_error: RuntimeError | None = None
    for attempt in range(attempts):
        try:
            return _find_declared_disk(serial, expected_size)
        except _MissingDeclaredDisk as exc:
            last_error = exc
        if attempt + 1 < attempts:
            _run_capture("udevadm settle", check=False)
            time.sleep(1)
    assert last_error is not None
    raise last_error


def _wipefs_signatures(device_path: str) -> list[str]:
    result = _run_capture(
        f"wipefs --no-act --noheadings --output TYPE {shlex.quote(device_path)}",
        check=False,
    )
    if result.returncode != 0:
        detail = command_error(result, "wipefs failed")
        raise RuntimeError(f"Could not inspect {device_path} for signatures: {detail}")
    return [line.strip() for line in (result.stdout or "").splitlines() if line.strip()]


def _verified_partition(
    disk: dict[str, Any],
    serial: str,
    expected_size: str,
) -> str:
    """Return the partition on a disk that setup prepared before it used LVM."""

    children = disk.get("children") or []
    if disk.get("pttype") != "gpt" or len(children) != 1:
        raise RuntimeError(
            f"VM data disk {serial!r} must contain exactly one GPT partition"
        )
    partition = children[0]
    if not isinstance(partition, dict) or partition.get("type") != "part":
        raise RuntimeError(f"VM data disk {serial!r} has an unexpected child device")
    reported_size = partition.get("size")
    if (
        isinstance(reported_size, bool)
        or not isinstance(reported_size, (int, str))
        or (
            isinstance(reported_size, str)
            and not re.fullmatch(r"[0-9]+", reported_size)
        )
    ):
        raise RuntimeError(
            f"VM data partition for {serial!r} did not report a valid size"
        )
    partition_bytes = int(reported_size)
    if partition_bytes <= 0:
        raise RuntimeError(
            f"VM data partition for {serial!r} did not report a valid size"
        )
    expected_bytes = storage_size_kib(expected_size) * 1024
    minimum_partition_bytes = max(
        1, expected_bytes - PARTITION_SIZE_TOLERANCE_BYTES
    )
    if partition_bytes < minimum_partition_bytes:
        raise RuntimeError(
            f"VM data partition for {serial!r} is smaller than declared: "
            f"{partition_bytes} bytes < {expected_bytes} bytes "
            f"(allowing {PARTITION_SIZE_TOLERANCE_BYTES} bytes for GPT and "
            "alignment overhead)"
        )
    return _device_path(partition)


def _filesystem_uuid(device_path: str) -> str:
    result = _run_capture(
        f"blkid --match-tag UUID --output value {shlex.quote(device_path)}",
        check=False,
    )
    uuid = (result.stdout or "").strip()
    if result.returncode != 0 or not re.fullmatch(r"[A-Fa-f0-9-]{8,64}", uuid):
        raise RuntimeError(f"Could not read a filesystem UUID from {device_path}")
    return uuid


def _ensure_filesystem(device_path: str, filesystem: str) -> str:
    partition = _find_device_by_path(device_path)
    if partition is None:
        raise RuntimeError(f"Block device disappeared before formatting: {device_path}")

    current_filesystem = partition.get("fstype")
    if current_filesystem:
        if current_filesystem != filesystem:
            raise RuntimeError(
                f"{device_path} contains {current_filesystem}, expected {filesystem}; "
                "refusing to reformat"
            )
        lsblk_uuid = partition.get("uuid")
        if isinstance(lsblk_uuid, str) and re.fullmatch(r"[A-Fa-f0-9-]{8,64}", lsblk_uuid):
            return lsblk_uuid
        return _filesystem_uuid(device_path)

    signatures = _wipefs_signatures(device_path)
    if signatures:
        raise RuntimeError(
            f"Refusing to format {device_path}; signatures found: "
            + ", ".join(signatures)
        )
    if _has_mountpoint(partition):
        raise RuntimeError(f"Refusing to format mounted partition {device_path}")

    if filesystem == "ext4":
        _run_capture(f"mkfs.ext4 -F -m 0 {shlex.quote(device_path)}")
    elif filesystem == "xfs":
        _run_capture(f"mkfs.xfs -f {shlex.quote(device_path)}")
    elif filesystem == "btrfs":
        _run_capture(
            f"mkfs.btrfs -d single -m dup {shlex.quote(device_path)}"
        )
    else:
        raise RuntimeError(f"Unsupported VM data filesystem: {filesystem}")
    _run_capture("udevadm settle")
    return _filesystem_uuid(device_path)


def _lvm_volume_groups(data_name: str) -> tuple[str, str]:
    """Return the current and retained LVM VG names for a validated disk name."""

    suffix = data_name.replace("-", "_")
    return f"basaltwater_{suffix}", f"it_{suffix}"


def _is_lvm_disk(disk: dict[str, Any]) -> bool:
    return disk.get("fstype") == "LVM2_member"


def _assert_blank_disk(disk: dict[str, Any]) -> str:
    """Return a whole-disk path only when it is safe to initialize for LVM."""

    disk_path = _device_path(disk)
    serial = str(disk.get("serial"))
    if any(
        (
            disk.get("children"),
            disk.get("fstype"),
            disk.get("pttype"),
            _has_mountpoint(disk),
        )
    ):
        raise RuntimeError(f"Refusing nonblank VM data disk {serial!r} ({disk_path})")
    signatures = _wipefs_signatures(disk_path)
    if signatures:
        raise RuntimeError(
            f"Refusing VM data disk {serial!r}; signatures found: "
            + ", ".join(signatures)
        )
    return disk_path


def _volume_group_of(device_path: str) -> str:
    """Return the VG that owns an LVM disk, or an empty string for an unused one."""

    result = _run_capture(
        "pvs --noheadings --readonly --options vg_name -- "
        f"{shlex.quote(device_path)}",
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"Could not identify the LVM volume group on {device_path}: "
            + command_error(result, "pvs failed")
        )
    return (result.stdout or "").strip()


def _logical_volumes(volume_group: str) -> dict[str, str]:
    """Return each visible volume in a managed VG with its cache mode, if any."""

    result = _run_capture(
        "lvs --noheadings --readonly --separator '|' --options lv_name,cache_mode -- "
        f"{shlex.quote(volume_group)}",
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"Could not inspect LVM volume group {volume_group}: "
            + command_error(result, "lvs failed")
        )
    volumes: dict[str, str] = {}
    for line in (result.stdout or "").splitlines():
        name, separator, mode = line.strip().partition("|")
        if separator and name:
            volumes[name] = mode.strip()
    return volumes


def _prepare_data_volume(
    data_name: str, disk: dict[str, Any], *, recorded_group: str | None = None,
) -> str:
    """Create or verify the LVM volume that holds one data disk.

    Every new data disk gets its own volume group, so a cache disk can join or
    leave it later without moving the data. Creation that stopped partway
    continues from the group already on the disk. A recorded disk is only
    verified, because a missing volume there means lost data.
    """

    groups = _lvm_volume_groups(data_name)
    disk_path = _device_path(disk)
    if recorded_group is not None and recorded_group not in groups:
        raise RuntimeError("Invalid recorded VM storage volume group")
    volume_group = _volume_group_of(disk_path) if _is_lvm_disk(disk) else ""
    if volume_group:
        if volume_group not in ({recorded_group} if recorded_group else set(groups)):
            raise RuntimeError(
                f"VM data disk {data_name} belongs to LVM volume group "
                f"{volume_group}, expected {recorded_group or groups[0]}"
            )
    elif recorded_group is not None:
        raise RuntimeError(f"Recorded VM storage volume group is missing: {recorded_group}")
    else:
        # An LVM label without a group is an interrupted vgcreate and holds no data.
        if not _is_lvm_disk(disk):
            _assert_blank_disk(disk)
        volume_group = groups[0]
        _run_capture(f"vgcreate --yes {shlex.quote(volume_group)} {shlex.quote(disk_path)}")
    if "data" not in _logical_volumes(volume_group):
        if recorded_group is not None:
            raise RuntimeError(f"Recorded VM storage volume is missing: {volume_group}/data")
        _run_capture(
            "lvcreate --yes --name data --extents 100%PVS "
            f"{shlex.quote(volume_group)} {shlex.quote(disk_path)}"
        )
        _run_capture("udevadm settle")
    return volume_group


def _data_volume_path(volume_group: str) -> str:
    mapped_path = f"/dev/mapper/{volume_group}-data"
    if _find_device_by_path(mapped_path) is None:
        raise RuntimeError(f"LVM volume is not visible: {mapped_path}")
    return mapped_path


def _prepare_lvm_cache(
    cache: VMStorageCache,
    *,
    data_disk: dict[str, Any],
    cache_disk: dict[str, Any],
    prior: dict[str, Any] | None = None,
    mounted: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Create or verify the cache on one data disk's volume.

    ``prior`` is the recorded cache and ``mounted`` the recorded data mount.

    The data volume may already hold a mounted filesystem. LVM attaches the
    cache underneath it. Each step checks what the previous attempt left, so a
    rerun finishes an interrupted attachment.
    """

    if (data_disk.get("children") or data_disk.get("pttype")) and not _is_lvm_disk(data_disk):
        raise RuntimeError(
            f"VM data disk {cache.data_name} holds a plain partition, which LVM cannot "
            "cache. Add a new cached disk and copy the data to it."
        )
    if prior is not None and prior.get("cache_name") != cache.cache_name:
        raise RuntimeError("Recorded VM cache device selection changed")
    if mounted is not None and not _is_lvm_disk(data_disk):
        raise RuntimeError(f"Recorded VM disk is now blank: {cache.data_name}")
    recorded_group = (prior or mounted or {}).get("volume_group")
    if prior is not None and recorded_group is None:
        raise RuntimeError("Invalid recorded VM cache volume group")
    volume_group = _prepare_data_volume(
        cache.data_name, data_disk, recorded_group=recorded_group,
    )
    logical_volume = f"{volume_group}/data"
    data_path = _device_path(data_disk)
    cache_path = _device_path(cache_disk)
    volumes = _logical_volumes(volume_group)
    observed_mode = volumes.get("data", "")
    cache_group = _volume_group_of(cache_path) if _is_lvm_disk(cache_disk) else ""
    if cache_group not in {"", volume_group}:
        raise RuntimeError(
            f"LVM cache volume group {volume_group} does not own {cache_path}"
        )
    if not cache_group and (observed_mode or prior is not None):
        raise RuntimeError(f"Recorded LVM cache disk is missing from {volume_group}")
    if observed_mode:
        if observed_mode != cache.mode:
            raise RuntimeError(
                f"LVM cache {logical_volume} uses {observed_mode}, expected {cache.mode}"
            )
    elif prior is not None:
        raise RuntimeError(f"Recorded LVM cache is missing: {logical_volume}")
    else:
        if not cache_group:
            if not _is_lvm_disk(cache_disk):
                _assert_blank_disk(cache_disk)
            _run_capture(
                f"vgextend --yes {shlex.quote(volume_group)} {shlex.quote(cache_path)}"
            )
        if "cache" not in volumes:
            _run_capture(
                "lvcreate --yes --name cache --extents 100%PVS "
                f"{shlex.quote(volume_group)} {shlex.quote(cache_path)}"
            )
        _run_capture(
            "lvconvert --yes --type cache "
            f"--cachevol {shlex.quote(volume_group + '/cache')} "
            f"--cachemode {shlex.quote(cache.mode)} "
            f"{shlex.quote(logical_volume)}"
        )
        _run_capture("udevadm settle")

    return {
        "data_name": cache.data_name,
        "cache_name": cache.cache_name,
        "mode": cache.mode,
        "volume_group": volume_group,
        "logical_volume": logical_volume,
        "device": _data_volume_path(volume_group),
        "data_device": data_path,
        "cache_device": cache_path,
        "data_serial": data_disk.get("serial"),
        "cache_serial": cache_disk.get("serial"),
    }


def _remove_lvm_cache(prior: dict[str, Any]) -> None:
    """Write back and detach a recorded cache, leaving its disk blank.

    The data volume stays mounted. Steps that an earlier attempt finished are
    skipped.
    """

    data_name = prior["data_name"]
    volume_group = prior.get("volume_group")
    if volume_group not in _lvm_volume_groups(data_name):
        raise RuntimeError("Invalid recorded VM cache volume group")
    serials = storage_disk_serials(prior["cache_name"])
    if prior.get("cache_serial") is not None:
        if prior["cache_serial"] not in serials:
            raise RuntimeError(f"Recorded VM cache disk identity is invalid for {data_name}")
        serials = (prior["cache_serial"],)
    volumes = _logical_volumes(volume_group)
    if "data" not in volumes:
        raise RuntimeError(f"Recorded VM storage volume is missing: {volume_group}/data")
    if volumes["data"]:
        _run_capture(f"lvconvert --yes --uncache {shlex.quote(volume_group + '/data')}")
    elif "cache" in volumes:
        _run_capture(f"lvremove --yes {shlex.quote(volume_group + '/cache')}")
    disks = [
        device for device in _lsblk()
        if device.get("type") == "disk" and device.get("serial") in serials
    ]
    if len(disks) != 1 or not _is_lvm_disk(disks[0]):
        # Already released, or detached from the VM after an earlier attempt.
        return
    cache_path = _device_path(disks[0])
    owner = _volume_group_of(cache_path)
    if owner == volume_group:
        _run_capture(f"vgreduce {shlex.quote(volume_group)} {shlex.quote(cache_path)}")
    elif owner:
        raise RuntimeError(f"VM cache disk {cache_path} belongs to another volume group: {owner}")
    _run_capture(f"pvremove --yes {shlex.quote(cache_path)}")


def _data_device(
    data_name: str,
    disk: dict[str, Any],
    serial: str,
    expected_size: str,
    *,
    recorded_group: str | None = None,
) -> tuple[str, str | None]:
    """Return a data disk's filesystem device and its VG, creating a blank one."""

    if disk.get("children") and not _is_lvm_disk(disk):
        if recorded_group is not None:
            raise RuntimeError(f"Recorded VM storage volume group is missing: {recorded_group}")
        return _verified_partition(disk, serial, expected_size), None
    volume_group = _prepare_data_volume(data_name, disk, recorded_group=recorded_group)
    return _data_volume_path(volume_group), volume_group


def _reject_symlinked_mount_path(path: str) -> None:
    current = os.path.sep
    for component in os.path.abspath(path).split(os.path.sep):
        if not component:
            continue
        current = os.path.join(current, component)
        if os.path.lexists(current) and os.path.islink(current):
            raise RuntimeError(f"Refusing symlinked VM storage mount path: {current}")


def _mounted_info(path: str) -> tuple[str, str] | None:
    result = _run_capture(
        f"findmnt --json --nofsroot --target {shlex.quote(path)} "
        "--output SOURCE,FSTYPE,TARGET,FSROOT",
        check=False,
    )
    if result.returncode != 0:
        return None
    try:
        payload = json.loads(result.stdout or "{}")
    except json.JSONDecodeError as exc:
        raise RuntimeError("findmnt returned invalid JSON") from exc
    filesystems = payload.get("filesystems")
    if not isinstance(filesystems, list) or not filesystems:
        return None
    record = filesystems[0]
    if not isinstance(record, dict) or record.get("target") != path:
        return None
    source = record.get("source")
    filesystem = record.get("fstype")
    if not isinstance(source, str) or not isinstance(filesystem, str):
        raise RuntimeError(f"findmnt returned incomplete mount data for {path}")
    if filesystem == "btrfs":
        if record.get("fsroot") != "/":
            raise RuntimeError(
                f"Refusing Btrfs subvolume mount at {path}; "
                "only the top-level filesystem mount is supported"
            )
        if "[" in source or "]" in source:
            raise RuntimeError(
                f"Refusing Btrfs subvolume source alias at {path}"
            )
    return source, filesystem


def _systemd_mount_unit(path: str) -> str:
    result = _run_capture(
        f"systemd-escape --path --suffix=mount {shlex.quote(path)}"
    )
    unit = (result.stdout or "").strip()
    if not unit.endswith(".mount") or "/" in unit or any(
        ord(character) < 32 for character in unit
    ):
        raise RuntimeError(f"systemd returned an invalid mount unit for {path}")
    return unit


def _verify_active_mount(
    mount: VMStorageMount,
    expected_uuid: str,
) -> tuple[str, str]:
    mounted = _mounted_info(mount.path)
    if mounted is None:
        raise RuntimeError(f"Required VM data mount is not active: {mount.path}")
    source, filesystem = mounted
    if filesystem != mount.filesystem:
        raise RuntimeError(
            f"{mount.path} is mounted as {filesystem}, expected {mount.filesystem}"
        )
    actual_uuid = _filesystem_uuid(source)
    if actual_uuid != expected_uuid:
        raise RuntimeError(
            f"{mount.path} is backed by UUID {actual_uuid}, expected {expected_uuid}"
        )
    return source, filesystem


def _prepare_mount(
    mount: VMStorageMount,
    disk_size: str,
    serial: str,
    bus_slot: str,
    cache_record: dict[str, Any] | None = None,
    prior: dict[str, Any] | None = None,
) -> dict[str, Any]:
    _reject_symlinked_mount_path(mount.path)
    mounted = _mounted_info(mount.path)
    if mounted is None and os.path.lexists(mount.path):
        if not os.path.isdir(mount.path):
            raise RuntimeError(f"VM storage mount path is not a directory: {mount.path}")
        if os.listdir(mount.path):
            raise RuntimeError(
                f"VM storage mount path must be empty before first use: {mount.path}"
            )

    disk = _wait_for_declared_disk(serial, disk_size)
    serial = str(disk.get("serial") or serial)
    volume_group = cache_record["volume_group"] if cache_record is not None else None
    device_path = cache_record["device"] if cache_record is not None else None
    if prior is not None:
        if prior.get("serial") != serial:
            raise RuntimeError(f"Recorded VM disk identity changed for {mount.name}")
        # A missing filesystem on a previously managed disk is not a blank-disk
        # initialization request. Check before any partitioning or formatting.
        if not disk.get("children"):
            raise RuntimeError(f"Recorded VM disk is now blank: {mount.name}")
        if device_path is None:
            device_path, volume_group = _data_device(
                mount.name, disk, serial, disk_size,
                recorded_group=prior.get("volume_group"),
            )
        if _filesystem_uuid(device_path) != prior.get("uuid"):
            raise RuntimeError(f"Recorded VM filesystem changed for {mount.name}")
    if mounted is not None and not (disk.get("children") or []):
        raise RuntimeError(
            f"Refusing to prepare blank VM data disk {serial!r} while "
            f"{mount.path} is already mounted"
        )
    if device_path is None:
        device_path, volume_group = _data_device(mount.name, disk, serial, disk_size)
    filesystem_uuid = _ensure_filesystem(device_path, mount.filesystem)

    if mounted is None:
        if not os.path.lexists(mount.path):
            os.makedirs(mount.path, mode=0o755)
        verified_source = None
    else:
        verified_source, _verified_fs = _verify_active_mount(mount, filesystem_uuid)

    unit = _systemd_mount_unit(mount.path)
    unit_path = os.path.join("/etc/systemd/system", unit)
    mount_options = (
        "defaults,subvolid=5" if mount.filesystem == "btrfs" else "defaults"
    )
    if mount.compression:
        mount_options += f",compress={mount.compression}"
    unit_text = (
        "[Unit]\n"
        f"Description=basaltwater VM data mount {mount.name}\n"
        "Before=local-fs.target\n\n"
        "[Mount]\n"
        f"What=/dev/disk/by-uuid/{filesystem_uuid}\n"
        f"Where={mount.path}\n"
        f"Type={mount.filesystem}\n"
        f"Options={mount_options}\n\n"
        "[Install]\n"
        "RequiredBy=local-fs.target\n"
    )
    unit_current = False
    if verified_source is not None and os.path.isfile(unit_path) and not os.path.islink(unit_path):
        try:
            if stat.S_IMODE(os.stat(unit_path).st_mode) == 0o644:
                with open(unit_path, "r", encoding="utf-8") as existing_unit:
                    if existing_unit.read() == unit_text:
                        state_result = _run_capture(
                            f"systemctl show {shlex.quote(unit)} "
                            "--property=LoadState,ActiveState,UnitFileState,NeedDaemonReload,RequiredBy,WantedBy --no-pager",
                            check=False,
                        )
                        state = dict(
                            line.split("=", 1)
                            for line in (getattr(state_result, "stdout", None) or "").splitlines()
                            if "=" in line
                        )
                        unit_current = (
                            state_result.returncode == 0
                            and state.get("LoadState") == "loaded"
                            and state.get("ActiveState") == "active"
                            and state.get("UnitFileState") == "enabled"
                            and state.get("NeedDaemonReload") == "no"
                            and "local-fs.target" in state.get("RequiredBy", "").split()
                            and not state.get("WantedBy", "").strip()
                        )
        except OSError:
            unit_current = False
    if unit_current and verified_source is not None:
        source = verified_source
    else:
        write_text_atomic(unit_path, unit_text, mode=0o644)
        _run_capture("systemctl daemon-reload")
        # Reenable removes stale Wants links from older versions and installs the
        # current RequiredBy link before the mount is started.
        _run_capture(f"systemctl reenable {shlex.quote(unit)}")
        _run_capture(f"systemctl start {shlex.quote(unit)}")
        source, _filesystem = _verify_active_mount(mount, filesystem_uuid)

    marker = {
        "schema_version": STORAGE_SCHEMA_VERSION,
        "name": mount.name,
        "serial": serial,
        "bus_slot": bus_slot,
        "uuid": filesystem_uuid,
        "filesystem": mount.filesystem,
        "mount_path": mount.path,
    }
    if cache_record is not None:
        marker["cache"] = cache_record
    marker_path = os.path.join(mount.path, STORAGE_MARKER)
    marker_bytes = (json.dumps(marker, indent=2, sort_keys=True, allow_nan=False) + "\n").encode("utf-8")
    marker_current = False
    if os.path.isfile(marker_path) and not os.path.islink(marker_path):
        try:
            if stat.S_IMODE(os.stat(marker_path).st_mode) == 0o644:
                with open(marker_path, "rb") as marker_file:
                    marker_current = marker_file.read() == marker_bytes
        except OSError:
            marker_current = False
    if not marker_current:
        write_json_atomic(
            marker_path,
            marker,
            mode=0o644,
            sort_keys=True,
        )
    return {
        **marker,
        "device": device_path,
        "volume_group": volume_group,
        "active_source": source,
        "mount_unit": unit,
        "policy": mount.policy,
    }


def _prefer_foreground_work_on_hard_drives() -> None:
    """Select BFQ, the scheduler that applies I/O priorities, on data disks.

    Virtual disks default to no scheduler, so a backup could otherwise make
    every other read wait. Disks declared as SSDs are not rotational. The root
    disk is left alone: it is often an SSD that was never declared as one.
    """
    # The property that holds the serial depends on how the disk reports it.
    rule = "# Managed by Basaltwater\n" + "".join(
        'ACTION=="add|change", SUBSYSTEM=="block", ENV{DEVTYPE}=="disk", KERNEL=="sd*", '
        f'ENV{{{serial}}}=="bw-*|it-*", ATTR{{queue/rotational}}=="1", ATTR{{queue/scheduler}}="bfq"\n'
        for serial in ("ID_SCSI_SERIAL", "ID_SERIAL_SHORT")
    )
    try:
        if read_regular_file(_HARD_DRIVE_RULE, max_bytes=4096) == rule.encode():
            return
    except FileNotFoundError:
        pass
    write_text_atomic(_HARD_DRIVE_RULE, rule, mode=0o644)
    for command in ("udevadm control --reload",
                    "udevadm trigger --action=change --subsystem-match=block --sysname-match=sd*",
                    "udevadm settle"):
        if _run_capture(command, check=False).returncode:
            print("  ! Hard drive scheduling starts after the next restart")
            return


def setup_vm_storage(config: SetupConfig) -> None:
    """Prepare every declared blank VM data disk before application setup."""

    mounts = storage_mounts(config)
    if not mounts:
        return
    caches = storage_caches(config)
    if is_dry_run():
        for cache in caches:
            print(
                f"  [DRY-RUN] Would cache VM data disk {cache.data_name} "
                f"with {cache.cache_name} ({cache.mode})"
            )
        for mount in mounts:
            print(
                f"  [DRY-RUN] Would prepare VM data disk {mount.name} at "
                f"{mount.path} ({mount.filesystem})"
            )
        return

    disk_by_name = {disk.name: disk for disk in data_disks(config)}
    previous = _load_storage_state()
    old_mounts = {record["name"]: record for record in previous.get("mounts", [])}
    old_caches = {record["data_name"]: record for record in previous.get("caches", [])}
    for name, record in old_mounts.items():
        if name in disk_by_name:
            disk = disk_by_name[name]
            observed = _find_declared_disk(disk.serial, disk.size)
            if observed.get("serial") != record["serial"]:
                raise RuntimeError(f"Recorded VM disk identity changed for {name}")
    for cache in caches:
        prior = old_caches.get(cache.data_name)
        if prior is None:
            continue
        for name, field in ((cache.data_name, "data_serial"), (cache.cache_name, "cache_serial")):
            if prior.get(field) is not None:
                disk = disk_by_name[name]
                if _find_declared_disk(disk.serial, disk.size).get("serial") != prior[field]:
                    raise RuntimeError(f"Recorded VM cache disk identity changed for {name}")
    disk_slots = {
        disk.name: f"scsi{index}"
        for index, disk in enumerate(data_disks(config), 1)
    }
    package_list = ["lvm2", "e2fsprogs", "xfsprogs", "util-linux"]
    if any(mount.filesystem == "btrfs" for mount in mounts):
        package_list.append("btrfs-progs")
    if caches:
        package_list.append("thin-provisioning-tools")
    missing = missing_packages(package_list)
    if missing:
        dependencies = _run_capture(
            "apt-get install -y -qq " + " ".join(shlex.quote(pkg) for pkg in missing)
        )
        if dependencies.returncode != 0:
            raise RuntimeError("VM storage setup dependencies could not be installed")

    cached_names = {cache.data_name for cache in caches}
    for mount in mounts:
        # Setup always receives the complete layout, so a recorded cache that is
        # no longer declared was removed on purpose.
        if mount.name in cached_names or mount.name not in old_caches:
            continue
        removed = old_caches[mount.name]
        _remove_lvm_cache(removed)
        del old_caches[mount.name]
        _write_storage_state(list(old_mounts.values()), list(old_caches.values()))
        print(f"  Removed cache {removed['cache_name']} from VM data disk {mount.name}")

    cache_records: list[dict[str, Any]] = []
    cache_by_data_name: dict[str, dict[str, Any]] = {}
    for cache in caches:
        if cache.mode == "writeback":
            print(
                "  ! LVM writeback caching accepts extra data-loss risk if the "
                "cache device fails; use writethrough unless that risk is intentional"
            )
        data_disk = disk_by_name.get(cache.data_name)
        cache_disk = disk_by_name.get(cache.cache_name)
        if data_disk is None or cache_disk is None:
            raise RuntimeError(
                f"Incomplete VM cache declaration for {cache.data_name}"
            )
        cache_record = _prepare_lvm_cache(
            cache,
            data_disk=_wait_for_declared_disk(data_disk.serial, data_disk.size),
            cache_disk=_wait_for_declared_disk(cache_disk.serial, cache_disk.size),
            prior=old_caches.get(cache.data_name),
            mounted=old_mounts.get(cache.data_name),
        )
        cache_record.update(
            {
                "data_pool": data_disk.pool,
                "cache_pool": cache_disk.pool,
                "data_requested_size": data_disk.size,
                "cache_requested_size": cache_disk.size,
            }
        )
        cache_records.append(cache_record)
        cache_by_data_name[cache.data_name] = cache_record
        old_caches[cache.data_name] = cache_record
        _write_storage_state(list(old_mounts.values()), list(old_caches.values()))
        print(
            f"  Cached VM data disk {cache.data_name} with "
            f"{cache.cache_name} ({cache.mode})"
        )

    records: list[dict[str, Any]] = []
    for mount in mounts:
        disk = disk_by_name.get(mount.name)
        if disk is None:
            raise RuntimeError(f"No VM data disk declaration exists for {mount.name}")
        cache_record = cache_by_data_name.get(mount.name)
        record = _prepare_mount(
            mount,
            disk.size,
            disk.serial,
            disk_slots[mount.name],
            cache_record=cache_record,
            prior=old_mounts.get(mount.name),
        )
        record = {**record, "pool": disk.pool, "requested_size": disk.size}
        records.append(record)
        old_mounts[mount.name] = record
        _write_storage_state(list(old_mounts.values()), list(old_caches.values()))
        print(f"  Mounted VM data disk {mount.name} at {mount.path}")

    _write_storage_state(records, cache_records)
    _prefer_foreground_work_on_hard_drives()


def assert_declared_storage_mount(config: SetupConfig, path: str) -> None:
    """Verify the declared mount containing ``path`` before an application write."""

    mounts = storage_mounts(config)
    if not mounts:
        return

    def require_normalized_absolute_path(value: str, label: str) -> None:
        if not isinstance(value, str):
            raise ValueError(f"{label} must be a normalized absolute path: {value}")
        validate_filesystem_path(value)
        if (
            not os.path.isabs(value)
            or value.startswith("//")
            or os.path.normpath(value) != value
        ):
            raise ValueError(f"{label} must be a normalized absolute path: {value}")

    require_normalized_absolute_path(path, "Storage write path")
    for mount in mounts:
        require_normalized_absolute_path(mount.path, "Declared VM storage mount path")

    matching = [
        mount
        for mount in mounts
        if path == mount.path or path.startswith(mount.path + os.sep)
    ]
    if not matching:
        return
    mount = max(matching, key=lambda item: len(item.path))
    marker_path = os.path.join(mount.path, STORAGE_MARKER)
    _reject_symlinked_mount_path(marker_path)
    try:
        marker = read_json_file(marker_path)
    except (OSError, ValueError) as exc:
        raise RuntimeError(
            f"Required VM storage marker is missing or invalid: {marker_path}"
        ) from exc
    if not isinstance(marker, dict) or marker.get("name") != mount.name:
        raise RuntimeError(f"VM storage marker does not match {mount.name}: {marker_path}")
    expected_uuid = marker.get("uuid")
    if not isinstance(expected_uuid, str) or not expected_uuid:
        raise RuntimeError(f"VM storage marker has no UUID: {marker_path}")
    _verify_active_mount(mount, expected_uuid)

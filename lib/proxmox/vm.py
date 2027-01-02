#!/usr/bin/env python3
"""Proxmox VM provisioning via SSH using ``qm`` + cloud-init.

Mirrors :mod:`lib.proxmox.node`'s LXC provisioning so that the rest of the
setup pipeline can hand off to ``remote_setup`` regardless of whether the
target is an LXC container or a VM.

The flow is:

1. Resolve the cloud image (curated catalog, explicit URL, or pre-uploaded
   ``storage:import/...`` / ``storage:iso/...`` reference).
2. Download or reuse the qcow2 on the Proxmox node and verify its SHA-512.
3. Allocate the next VMID, detect the bridge / gateway / nameservers (reused
   helpers from :mod:`lib.proxmox.node`).
4. ``qm create`` with a serial console and virtio-scsi. Desktop/RDP guests
   and Debian 13 catalog images also receive a VirtIO display.
5. Import the qcow2 with ``scsi0``'s ``import-from`` option into the root
   storage, set boot order, attach a cloud-init drive.
6. Cloud-init: user/SSH key/IP from basaltwater, then resize to the requested
   size and ``qm start``.
7. Verify the guest agent, SSH reachability and cloud-init. Enroll the
   guest host key and detach the temporary user-data snippet.
"""

from __future__ import annotations

from collections import Counter
import hashlib
import ipaddress
import json
import os
import re
import secrets
import shlex
import subprocess
import time
from dataclasses import dataclass
from typing import Optional, cast

from lib.cloud_images import (
    CloudImage,
    cloud_image_url_filename,
    is_local_image_ref,
    is_sha512_digest,
    parse_image_argument,
    resolve_cloud_image,
)
from lib.command_results import command_error
from lib.config import SetupConfig
from lib.proxmox.guest import (
    GuestAlreadyExists,
    ProvisionError,
    _build_guest_hostname,
    _create_with_vmid_retry,
    _get_bridge_prefix_length,
    _get_guest_gateway,
    _get_host_nameservers,
    _get_next_vmid,
    _guest_ssh_reachable_from_controller,
    _resolve_public_key_path,
    _resolve_storage_pool,
    _ssh_opts,
    _ssh_run,
    _wait_for_guest_ssh,
    auto_detect_bridge,
    enroll_provisioned_guest_host_keys,
    find_guests_mentioning,
    guest_provisioning_locks,
    proxmox_storage_content_cache,
    read_guest_public_key,
    remote_proxmox_locks,
    require_amd64_guest_host,
    require_unused_guest_address,
)
from lib.proxmox.memory import (
    DEFAULT_BALLOON_TARGET_PERCENT,
    GuestMemoryAllocation,
    format_gib,
    parse_guest_memory_config,
    parse_guest_memory_mib,
)
from lib.proxmox.tasks import ProxmoxTaskError, resize_vm_disk, vm_disk_resize_command
from lib.proxmox.lifecycle import guest_startup, print_guest_lifecycle, reconcile_guest_lifecycle
from lib.types import NestedStrList, StrList
from lib.validation import parse_memory_mib, validate_filesystem_path
from lib.validators import validate_host, validate_ip_address, validate_username
from lib.vm_storage import (
    VMDataDisk,
    VMDiskHardware,
    data_disks,
    disk_hardware,
    has_home_mount,
    storage_disk_serials,
    storage_size_kib,
)


class VMAlreadyExists(GuestAlreadyExists):
    """Raised when a VM with the target IP already exists on the Proxmox node."""


@dataclass
class _ResolvedImage:
    """Either a digest-pinned remote URL or an existing storage reference."""
    url: Optional[str]
    sha512: Optional[str]
    filename: Optional[str]
    storage_ref: Optional[str]


@dataclass(frozen=True)
class _ExistingVM:
    """Identity fields read from one existing Proxmox VM configuration."""

    vmid: int
    name: str
    ipv4_addresses: tuple[str, ...]
    cores: Optional[int]
    memory_mib: Optional[int]
    balloon_min_mib: Optional[int]
    balloon_shares: Optional[int]
    cpu_type: Optional[str]
    scsi_disks: tuple[tuple[str, str], ...]
    network_bridges: tuple[tuple[str, str], ...]


_UNIT_TO_KIB = {"K": 1, "M": 1024, "G": 1024 * 1024, "T": 1024 * 1024 * 1024}
_CPU_TYPE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.+-]*$")


def _validate_cpu_type(value: str) -> str:
    """Return a safe Proxmox CPU model token."""

    cpu_type = (value or "").strip()
    if not _CPU_TYPE_RE.fullmatch(cpu_type):
        raise ProvisionError(
            "VM CPU type must be a Proxmox model name containing only letters, "
            "numbers, dots, underscores, plus signs, and hyphens"
        )
    return cpu_type


def _disk_hardware_value(
    volume: str,
    *,
    discard: bool,
    ssd: bool,
    backup: bool,
    serial: Optional[str] = None,
) -> str:
    """Apply basaltwater-managed hardware hints to a Proxmox disk value."""

    source_parts = volume.split(",")
    parts = source_parts[:1]
    has_iothread = False
    has_serial = False
    for part in source_parts[1:]:
        key, separator, _option_value = part.partition("=")
        if separator and key in {"discard", "ssd", "backup"}:
            continue
        if separator and key == "iothread":
            if not has_iothread:
                parts.append("iothread=1")
                has_iothread = True
            continue
        if serial is not None and separator and key == "serial":
            if not has_serial:
                parts.append(f"serial={serial}")
                has_serial = True
            continue
        parts.append(part)
    if not has_iothread:
        parts.append("iothread=1")
    if serial is not None and not has_serial:
        parts.append(f"serial={serial}")
    if discard:
        parts.append("discard=on")
    if ssd:
        parts.append("ssd=1")
    if not backup:
        parts.append("backup=0")
    return ",".join(parts)


def _disk_hardware_matches(
    value: str, *, discard: bool, ssd: bool, backup: bool
) -> bool:
    """Return whether one Proxmox disk has the requested managed hints."""

    options = {
        key: option_value
        for item in value.split(",")[1:]
        for key, separator, option_value in [item.partition("=")]
        if separator
    }
    return (
        (options.get("discard") == "on") == discard
        and (options.get("ssd") == "1") == ssd
        and (options.get("backup", "1") == "1") == backup
        and options.get("iothread") == "1"
    )


_MANAGED_DISK_OPTIONS = {"discard", "ssd", "backup", "iothread"}


def _disk_hardware_update_verified(
    original: str,
    observed: str,
    *,
    discard: bool,
    ssd: bool,
    backup: bool,
) -> bool:
    """Verify managed hints changed without losing provider disk metadata."""

    original_parts = original.split(",")
    observed_parts = observed.split(",")
    if (
        not original_parts
        or not observed_parts
        or original_parts[0] != observed_parts[0]
    ):
        return False

    def unowned_options(parts: list[str]) -> Counter[str]:
        return Counter(
            part
            for part in parts[1:]
            if part.partition("=")[0] not in _MANAGED_DISK_OPTIONS
        )

    original_options = unowned_options(original_parts)
    observed_options = unowned_options(observed_parts)
    if any(
        observed_options[option] < count
        for option, count in original_options.items()
    ):
        return False
    return _disk_hardware_matches(
        observed,
        discard=discard,
        ssd=ssd,
        backup=backup,
    )


def _disk_option(value: str, name: str) -> Optional[str]:
    """Return one comma-delimited Proxmox disk option."""

    for item in value.split(",")[1:]:
        key, separator, option_value = item.partition("=")
        if separator and key == name:
            return option_value
    return None


def _existing_managed_disks(
    vm: _ExistingVM,
    desired: dict[str, VMDiskHardware],
    *,
    allow_missing: Optional[set[str]] = None,
) -> dict[str, tuple[str, str]]:
    """Map declared logical disks to provider devices without adopting extras."""

    expected_serials = {
        serial: name
        for name in desired
        if name != "root"
        for serial in storage_disk_serials(name)
    }
    managed: dict[str, tuple[str, str]] = {}
    for device, value in vm.scsi_disks:
        logical_name: Optional[str] = None
        if device == "scsi0" and "root" in desired:
            logical_name = "root"
        else:
            serial = _disk_option(value, "serial")
            if serial is not None:
                logical_name = expected_serials.get(serial)
        if logical_name is None:
            continue
        if logical_name in managed:
            raise ProvisionError(
                f"VM {vm.vmid} has multiple provider disks identified as "
                f"'{logical_name}'"
            )
        managed[logical_name] = (device, value)

    allowed_missing = allow_missing or set()
    missing = [
        name
        for name in desired
        if name not in managed and name not in allowed_missing
    ]
    if missing:
        raise ProvisionError(
            f"VM {vm.vmid} is missing declared disk identities: "
            + ", ".join(missing)
        )
    return managed


def _verify_existing_storage_layout(
    vm: _ExistingVM,
    managed_disks: dict[str, tuple[str, str]],
    desired: dict[str, VMDataDisk],
) -> None:
    """Verify a GUI-migrated VM uses the newly declared storage pools."""

    for logical_name, disk in desired.items():
        _device, value = managed_disks[logical_name]
        volume = value.split(",", 1)[0]
        observed_pool, separator, _volume_name = volume.partition(":")
        if not separator or observed_pool != disk.pool:
            raise ProvisionError(
                f"VM {vm.vmid} disk '{logical_name}' uses storage "
                f"'{observed_pool or volume}', expected '{disk.pool}'"
            )
        observed_size = _disk_option(value, "size")
        if observed_size is None:
            raise ProvisionError(
                f"VM {vm.vmid} disk '{logical_name}' did not report its size"
            )
        if storage_size_kib(observed_size) < storage_size_kib(disk.size):
            raise ProvisionError(
                f"VM {vm.vmid} disk '{logical_name}' is {observed_size}, "
                f"smaller than the saved {disk.size} declaration"
            )


def _verify_existing_bridge(vm: _ExistingVM, desired_bridge: str) -> None:
    """Verify the primary NIC of a GUI-migrated VM uses the declared bridge."""

    bridges = dict(vm.network_bridges)
    observed = bridges.get("net0")
    if observed != desired_bridge:
        raise ProvisionError(
            f"VM {vm.vmid} net0 uses bridge '{observed or 'none'}', "
            f"expected '{desired_bridge}'"
        )


def _storage_specs_with_resolved_pools(
    specs: NestedStrList,
    root_pool: str,
    data_disk_specs: list[VMDataDisk],
) -> NestedStrList:
    """Replace logical disk pool declarations with resolved provider pools."""

    resolved_by_name = {disk.name: disk.pool for disk in data_disk_specs}
    resolved_specs: NestedStrList = []
    for spec in specs:
        if len(spec) == 3 and spec[0] == "root":
            resolved_specs.append(["root", root_pool, spec[2]])
        elif len(spec) == 3 and spec[0] in resolved_by_name:
            resolved_specs.append(
                [spec[0], resolved_by_name[spec[0]], spec[2]]
            )
        else:
            resolved_specs.append(list(spec))
    return resolved_specs


def _parse_size_kib(value: str, *, label: str) -> int:
    s = (value or "").strip()
    if not s:
        raise ProvisionError(f"{label} must be a non-empty string like '2G'")
    unit = s[-1].upper()
    if unit in _UNIT_TO_KIB:
        digits, multiplier = s[:-1], _UNIT_TO_KIB[unit]
    else:
        digits, multiplier = s, _UNIT_TO_KIB["M"]  # bare number = MiB
    try:
        n = int(digits)
    except ValueError as exc:
        raise ProvisionError(f"Invalid {label}: {value!r}") from exc
    if n <= 0:
        raise ProvisionError(f"{label} must be positive (got {value!r})")
    return n * multiplier


def _parse_memory_mb(value: str) -> int:
    """Convert a memory string like ``2G`` / ``512M`` to mebibytes."""
    try:
        return parse_memory_mib(value, "VM memory")
    except ValueError as exc:
        raise ProvisionError(str(exc)) from exc


def _parse_disk_size_gib(value: str) -> int:
    """Convert a storage amount like ``32G`` / ``2T`` / ``8192M`` to GiB."""
    size_kib = _parse_size_kib(value, label="VM disk size")
    if size_kib < 1024 * 1024:
        raise ProvisionError(f"VM disk must be at least 1G (got {value!r})")
    gib = (size_kib + (1024 * 1024) - 1) // (1024 * 1024)
    return gib


def _json_command(
    node_ip: str,
    user: str,
    ssh_opts: StrList,
    command: str,
) -> object:
    """Run a Proxmox JSON command or raise a capacity-inspection error."""
    result = _ssh_run(node_ip, user, ssh_opts, command, dry_run=False)
    if result.returncode != 0:
        detail = command_error(result)
        raise ProvisionError(f"{command} failed: {detail}")
    try:
        return json.loads(result.stdout or "")
    except json.JSONDecodeError as exc:
        raise ProvisionError(f"{command} returned invalid JSON") from exc


def _capacity_integer(value: object, label: str) -> int:
    """Validate integer API fields without truncating floats or accepting booleans."""
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        value = int(value)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ProvisionError(f"Proxmox returned an invalid {label}")
    return value


_READ_GUEST_MEMORY_CONFIGS = r"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import subprocess
import sys

specs = [item.split(":", 1) for item in sys.argv[1:]]


def _read_one(spec: list[str]) -> tuple[str, dict[str, object]]:
    guest_type, vmid = spec
    cmd = "qm" if guest_type == "qemu" else "pct"
    proc = subprocess.run([cmd, "config", vmid, "--current", "1"], capture_output=True, text=True, check=False)
    return vmid, {"rc": proc.returncode, "stdout": proc.stdout or "", "stderr": proc.stderr or ""}


with ThreadPoolExecutor(max_workers=min(4, max(1, len(specs)))) as executor:
    payload = dict(executor.map(_read_one, specs))
print(json.dumps(payload))
"""


def _running_guest_memory(
    node_ip: str,
    user: str,
    ssh_opts: StrList,
    node_name: str,
) -> list[GuestMemoryAllocation]:
    """Return balloon floors and ceilings for running guests on one node."""
    resources = _json_command(
        node_ip,
        user,
        ssh_opts,
        "pvesh get /cluster/resources --type vm --output-format json",
    )
    if not isinstance(resources, list):
        raise ProvisionError("Proxmox cluster resources response was not a list")

    local_guests: list[tuple[str, int]] = []
    seen_vmids: set[int] = set()
    for raw_resource in resources:
        if not isinstance(raw_resource, dict):
            raise ProvisionError("Proxmox returned an invalid guest inventory entry")
        resource_node = raw_resource.get("node")
        if not isinstance(resource_node, str) or not resource_node:
            raise ProvisionError("Proxmox guest inventory entry did not identify its node")
        if resource_node != node_name:
            continue
        if raw_resource.get("status") == "stopped":
            continue
        if raw_resource.get("status") != "running":
            raise ProvisionError("Proxmox returned an unknown local guest status")
        guest_type = raw_resource.get("type")
        if not isinstance(guest_type, str) or guest_type not in {"qemu", "lxc"}:
            raise ProvisionError("Proxmox returned an unknown local guest type")
        vmid = _capacity_integer(raw_resource.get("vmid"), "guest VMID")
        if not 100 <= vmid <= 999999999 or vmid in seen_vmids:
            raise ProvisionError("Proxmox returned an invalid or duplicate guest VMID")
        seen_vmids.add(vmid)
        local_guests.append((guest_type, vmid))

    if not local_guests:
        return []

    configs_by_vmid: dict[int, str] = {}
    if len(local_guests) == 1:
        guest_type, vmid = local_guests[0]
        command = "qm" if guest_type == "qemu" else "pct"
        result = _ssh_run(
            node_ip,
            user,
            ssh_opts,
            f"{command} config {vmid} --current 1",
            dry_run=False,
        )
        if result.returncode != 0:
            detail = command_error(result)
            raise ProvisionError(
                f"Could not inspect memory for running {guest_type} guest "
                f"{vmid}: {detail}"
            )
        configs_by_vmid[vmid] = result.stdout or ""
    else:
        specs = [f"{guest_type}:{vmid}" for guest_type, vmid in local_guests]
        result = _ssh_run(
            node_ip,
            user,
            ssh_opts,
            shlex.join(["python3", "-", *specs]),
            dry_run=False,
            log_cmd=f"Inspect current memory configs for {len(local_guests)} running guests",
            input_data=_READ_GUEST_MEMORY_CONFIGS,
        )
        if result.returncode != 0:
            detail = command_error(result)
            raise ProvisionError(f"Could not inspect memory for running guests: {detail}")
        try:
            payload = json.loads(result.stdout or "")
        except json.JSONDecodeError as exc:
            raise ProvisionError("Proxmox guest memory inspection returned invalid JSON") from exc
        if not isinstance(payload, dict):
            raise ProvisionError("Proxmox guest memory inspection returned invalid data")
        for guest_type, vmid in local_guests:
            entry = payload.get(str(vmid))
            if not isinstance(entry, dict) or type(entry.get("rc")) is not int:
                raise ProvisionError(
                    f"Could not inspect memory for running {guest_type} guest {vmid}: missing result"
                )
            if entry["rc"] != 0:
                detail = (str(entry.get("stderr") or "") or str(entry.get("stdout") or "")).strip() or f"exit {entry['rc']}"
                raise ProvisionError(
                    f"Could not inspect memory for running {guest_type} guest "
                    f"{vmid}: {detail}"
                )
            stdout = entry.get("stdout")
            if not isinstance(stdout, str):
                raise ProvisionError(
                    f"Could not inspect memory for running {guest_type} guest {vmid}: invalid output"
                )
            configs_by_vmid[vmid] = stdout

    allocations: list[GuestMemoryAllocation] = []
    for guest_type, vmid in local_guests:
        try:
            allocation = parse_guest_memory_config(
                configs_by_vmid[vmid],
                guest_type=guest_type,
                vmid=vmid,
            )
        except ValueError as exc:
            raise ProvisionError(
                f"Could not inspect memory for running {guest_type} guest {vmid}: {exc}"
            ) from exc
        allocations.append(allocation)
    return allocations


def _report_memory_capacity(
    *,
    node_ip: str,
    user: str,
    ssh_opts: StrList,
    proposed_minimum_mib: int,
    proposed_maximum_mib: int,
    replacing_vmid: Optional[int] = None,
) -> bool:
    """Report a fully inspected memory budget and whether its floors fit."""
    retaining_running_allocation = False
    try:
        hostname = _ssh_run(
            node_ip,
            user,
            ssh_opts,
            "hostname -s",
            dry_run=False,
        )
        if hostname.returncode != 0 or not (hostname.stdout or "").strip():
            raise ProvisionError("Could not determine the Proxmox node name")
        node_name = (hostname.stdout or "").strip()
        status = _json_command(
            node_ip,
            user,
            ssh_opts,
            f"pvesh get /nodes/{shlex.quote(node_name)}/status --output-format json",
        )
        node_config = _json_command(
            node_ip,
            user,
            ssh_opts,
            f"pvesh get /nodes/{shlex.quote(node_name)}/config --output-format json",
        )
        if not isinstance(status, dict) or not isinstance(node_config, dict):
            raise ProvisionError("Proxmox node memory response was not an object")
        memory = status.get("memory")
        if not isinstance(memory, dict):
            raise ProvisionError("Proxmox node status did not include memory values")
        total_bytes = _capacity_integer(memory.get("total"), "total host memory")
        used_bytes = _capacity_integer(memory.get("used"), "used host memory")
        total_mib = total_bytes // (1024 * 1024)
        used_mib = used_bytes // (1024 * 1024)
        if total_mib <= 0:
            raise ProvisionError("Proxmox reported zero total host memory")
        if used_bytes > total_bytes:
            raise ProvisionError("Proxmox reported host memory use above its total")
        target_percent = _capacity_integer(
            node_config.get(
                "ballooning-target",
                DEFAULT_BALLOON_TARGET_PERCENT,
            ),
            "node balloon target",
        )
        if target_percent > 100:
            raise ProvisionError("Proxmox node balloon target is outside 0–100")
        allocations = _running_guest_memory(
            node_ip,
            user,
            ssh_opts,
            node_name,
        )
        if replacing_vmid is not None:
            for allocation in allocations:
                if allocation.vmid == replacing_vmid:
                    # A pending decrease cannot free the running allocation.
                    retaining_running_allocation = (
                        allocation.minimum_mib > proposed_minimum_mib
                        or allocation.maximum_mib > proposed_maximum_mib
                    )
                    proposed_minimum_mib = max(
                        proposed_minimum_mib, allocation.minimum_mib,
                    )
                    proposed_maximum_mib = max(
                        proposed_maximum_mib, allocation.maximum_mib,
                    )
            allocations = [
                allocation
                for allocation in allocations
                if allocation.vmid != replacing_vmid
            ]
    except (ProvisionError, TypeError, ValueError) as exc:
        raise ProvisionError(
            f"Could not calculate Proxmox memory capacity: {exc}; "
            "repair the inspection and retry before creating, starting, or changing VM memory"
        ) from exc

    target_mib = (total_mib * target_percent) // 100
    current_minimum_mib = sum(item.minimum_mib for item in allocations)
    current_maximum_mib = sum(item.maximum_mib for item in allocations)
    after_minimum_mib = current_minimum_mib + proposed_minimum_mib
    after_maximum_mib = current_maximum_mib + proposed_maximum_mib

    def target_ratio(value: int) -> int:
        return (value * 100) // target_mib if target_mib else 0

    print("  Proxmox memory capacity:")
    print(
        f"    Host: {format_gib(total_mib)} total, {format_gib(used_mib)} used; "
        f"target {target_percent}% = {format_gib(target_mib)}"
    )
    print(
        f"    Running guests ({len(allocations)}): "
        f"floors {format_gib(current_minimum_mib)}, "
        f"burst maxima {format_gib(current_maximum_mib)}"
    )
    proposed_label = (
        f"updated VM {replacing_vmid}"
        if replacing_vmid is not None
        else "proposed VM"
    )
    if retaining_running_allocation:
        print(
            f"    VM {replacing_vmid}: retaining current allocation in the budget "
            "until its memory decrease takes effect"
        )
    print(
        f"    After {proposed_label}: "
        f"floors {format_gib(after_minimum_mib)} "
        f"({target_ratio(after_minimum_mib)}% of target), "
        f"burst maxima {format_gib(after_maximum_mib)} "
        f"({target_ratio(after_maximum_mib)}% of target)"
    )
    if used_mib > target_mib:
        print(
            "  ⚠ Current host memory use is already above the balloon target by "
            f"{format_gib(used_mib - target_mib)}"
        )
    if after_minimum_mib > target_mib:
        print(
            "  ⚠ Running guest floors plus this allocation exceed the balloon target by "
            f"{format_gib(after_minimum_mib - target_mib)}; ballooning cannot "
            "reclaim below those floors"
        )
    elif after_maximum_mib > target_mib:
        print(
            "  ⚠ Guest burst maxima exceed the balloon target by "
            f"{format_gib(after_maximum_mib - target_mib)}; simultaneous peaks "
            "will contend for memory"
        )
    return after_minimum_mib <= target_mib


def _enforce_memory_floor(memory_floor_safe: bool, allow_overcommit: bool) -> None:
    """Require explicit authorization for an unreclaimable floor over target."""
    if memory_floor_safe:
        return
    if allow_overcommit:
        print(
            "  ⚠ Continuing because --allow-memory-overcommit explicitly "
            "permits the unsafe floor"
        )
        return
    raise ProvisionError(
        "Refusing to provision a VM whose running memory floor would exceed "
        "the Proxmox balloon target; lower --balloon-min, stop another guest, "
        "or use --allow-memory-overcommit"
    )


def _preflight_data_disk_capacity(
    disks: list[VMDataDisk],
    node_ip: str,
    user: str,
    ssh_opts: StrList,
) -> None:
    """Conservatively require enough reported free capacity for data disks."""

    requested_by_pool: dict[str, int] = {}
    for disk in disks:
        requested_by_pool[disk.pool] = (
            requested_by_pool.get(disk.pool, 0) + storage_size_kib(disk.size)
        )

    if not requested_by_pool:
        return

    def _parse_available_kib(stdout: str) -> dict[str, int]:
        available: dict[str, int] = {}
        for line in stdout.splitlines()[1:]:
            fields = line.split()
            if len(fields) < 6 or fields[2] != "active":
                continue
            pool_name = fields[0]
            if pool_name not in requested_by_pool:
                continue
            try:
                available[pool_name] = int(fields[5])
            except ValueError as exc:
                raise ProvisionError(
                    f"Proxmox returned an invalid available-capacity value for '{pool_name}'"
                ) from exc
        return available

    if len(requested_by_pool) == 1:
        pool = next(iter(requested_by_pool))
        result = _ssh_run(
            node_ip,
            user,
            ssh_opts,
            f"pvesm status --storage {shlex.quote(pool)}",
            dry_run=False,
        )
        if result.returncode != 0:
            detail = command_error(result)
            raise ProvisionError(
                f"Could not inspect free capacity for storage pool '{pool}': {detail}"
            )
        available_by_pool = _parse_available_kib(result.stdout or "")
    else:
        result = _ssh_run(
            node_ip,
            user,
            ssh_opts,
            "pvesm status",
            dry_run=False,
        )
        if result.returncode != 0:
            detail = command_error(result)
            raise ProvisionError(
                f"Could not inspect free capacity for storage pools: {detail}"
            )
        available_by_pool = _parse_available_kib(result.stdout or "")

    for pool, requested_kib in requested_by_pool.items():
        available_kib = available_by_pool.get(pool)
        if available_kib is None:
            raise ProvisionError(
                f"Storage pool '{pool}' is not active or did not report available capacity"
            )
        if requested_kib > available_kib:
            requested_gib = (requested_kib + 1024 * 1024 - 1) // (1024 * 1024)
            available_gib = available_kib // (1024 * 1024)
            raise ProvisionError(
                f"Storage pool '{pool}' has {available_gib}G available but "
                f"{requested_gib}G of VM data disks were requested"
            )


def _needs_graphical_console(config: SetupConfig, image: CloudImage | None) -> bool:
    """Keep a display for Trixie GRUB even on servers (Debian bug #1111240)."""
    return config.include_desktop or config.enable_rdp or (
        image is not None and image["codename"] == "trixie"
    )


def _parse_existing_vm(vmid: int, config_text: str) -> _ExistingVM:
    """Extract provider identity and reconciled hardware fields for a VM."""

    name = ""
    addresses: list[str] = []
    cores: Optional[int] = None
    memory_mib: Optional[int] = None
    balloon_min_mib: Optional[int] = None
    balloon_shares: Optional[int] = None
    cpu_type: Optional[str] = None
    scsi_disks: list[tuple[str, str]] = []
    network_bridges: list[tuple[str, str]] = []
    for line in config_text.splitlines():
        key, separator, value = line.partition(":")
        if not separator:
            continue
        normalized_key = key.strip()
        if normalized_key == "name":
            name = value.strip()
            continue
        if normalized_key == "cpu":
            cpu_type = value.strip().split(",", 1)[0] or None
            continue
        if re.fullmatch(r"scsi\d+", normalized_key):
            scsi_disks.append((normalized_key, value.strip()))
            continue
        if re.fullmatch(r"net\d+", normalized_key):
            bridge = _disk_option(value.strip(), "bridge")
            if bridge:
                network_bridges.append((normalized_key, bridge))
            continue
        if normalized_key == "cores":
            try:
                parsed_cores = int(value.strip())
            except ValueError:
                continue
            cores = parsed_cores if parsed_cores > 0 else None
            continue
        if normalized_key == "memory":
            try:
                memory_mib = parse_guest_memory_mib(value.strip(), guest_type="qemu")
            except ValueError:
                continue
            continue
        if normalized_key in {"balloon", "shares"}:
            try:
                parsed_value = int(value.strip())
            except ValueError:
                continue
            if normalized_key == "balloon" and parsed_value >= 0:
                balloon_min_mib = parsed_value
            elif normalized_key == "shares" and parsed_value > 0:
                balloon_shares = parsed_value
            continue
        if not normalized_key.startswith("ipconfig"):
            continue
        for item in value.split(","):
            option, equals, option_value = item.strip().partition("=")
            if option != "ip" or not equals:
                continue
            try:
                interface = ipaddress.ip_interface(option_value)
            except ValueError:
                continue
            if isinstance(interface, ipaddress.IPv4Interface):
                addresses.append(str(interface.ip))
    return _ExistingVM(
        vmid=vmid,
        name=name,
        ipv4_addresses=tuple(addresses),
        cores=cores,
        memory_mib=memory_mib,
        balloon_min_mib=balloon_min_mib,
        balloon_shares=balloon_shares,
        cpu_type=cpu_type,
        scsi_disks=tuple(scsi_disks),
        network_bridges=tuple(network_bridges),
    )


def _find_existing_vms(
    node_ip: str,
    user: str,
    ssh_opts: StrList,
    target_ip: str,
    desired_name: Optional[str],
) -> list[_ExistingVM]:
    """Return identity data for QEMU VMs that may use this address or name."""

    existing: list[_ExistingVM] = []
    for vmid in find_guests_mentioning(node_ip, user, ssh_opts, "qm", [target_ip, desired_name or ""], ssh_run=_ssh_run):
        cfg = _ssh_run(node_ip, user, ssh_opts, f"qm config {vmid}", dry_run=False)
        if cfg.returncode != 0:
            detail = command_error(cfg)
            raise ProvisionError(f"Failed to inspect VM {vmid} on {node_ip}: {detail}")
        existing.append(_parse_existing_vm(vmid, cfg.stdout or ""))
    return existing


@dataclass(frozen=True)
class _DesiredVM:
    """Provider settings an existing VM should have. None leaves a setting as it is."""

    name: Optional[str] = None
    cores: Optional[int] = None
    memory_mib: Optional[int] = None
    balloon_min_mib: Optional[int] = None
    balloon_shares: Optional[int] = None
    cpu_type: Optional[str] = None
    disk_hardware: Optional[dict[str, VMDiskHardware]] = None
    storage_layout: Optional[dict[str, VMDataDisk]] = None
    bridge: Optional[str] = None

    def validate(self, attachments: set[str]) -> None:
        """Reject incomplete or impossible settings before reading the node."""

        if self.cores is not None and self.cores < 1:
            raise ProvisionError("VM cores must be at least 1")
        if (self.memory_mib is None) != (self.balloon_min_mib is None):
            raise ProvisionError(
                "VM memory reconciliation requires both a maximum and balloon minimum"
            )
        if (
            self.memory_mib is not None
            and self.balloon_min_mib is not None
            and not (self.memory_mib >= 1 and 0 <= self.balloon_min_mib <= self.memory_mib)
        ):
            raise ProvisionError("Invalid VM memory reconciliation values")
        if self.balloon_shares is not None and not 1 <= self.balloon_shares <= 50000:
            raise ProvisionError("VM balloon shares must be between 1 and 50000")
        for name, hardware in (self.disk_hardware or {}).items():
            if (
                not isinstance(hardware, VMDiskHardware)
                or hardware.name != name
                or not isinstance(hardware.discard, bool)
                or not isinstance(hardware.ssd, bool)
                or not isinstance(hardware.backup, bool)
            ):
                raise ProvisionError("Invalid per-device VM disk hardware settings")
        if "root" in attachments:
            raise ProvisionError("The existing VM root disk cannot be created additively")
        if attachments and not (
            attachments <= set(self.disk_hardware or {})
            and attachments <= set(self.storage_layout or {})
        ):
            raise ProvisionError(
                "Additive VM disks require complete storage and hardware declarations"
            )


@dataclass(frozen=True)
class _DiskChange:
    """A managed disk whose device options differ from the requested ones."""

    name: str
    device: str
    value: str
    hardware: VMDiskHardware

    @property
    def options(self) -> dict[str, bool]:
        return {
            "discard": self.hardware.discard,
            "ssd": self.hardware.ssd,
            "backup": self.hardware.backup,
        }

    @property
    def changes_model(self) -> bool:
        """Return whether the guest sees the change only after a restart."""

        return (
            (_disk_option(self.value, "discard") == "on") != self.hardware.discard
            or (_disk_option(self.value, "ssd") == "1") != self.hardware.ssd
            or _disk_option(self.value, "iothread") != "1"
        )

    def describe(self) -> str:
        return (
            f"{self.name} (discard={'on' if self.hardware.discard else 'off'}, "
            f"SSD={'on' if self.hardware.ssd else 'off'}, "
            f"backup={'on' if self.hardware.backup else 'off'})"
        )


@dataclass(frozen=True)
class _VMChanges:
    """The settings that differ between a VM and its declaration."""

    name: bool
    cores: bool
    memory: bool
    shares: bool
    cpu: bool
    disks: tuple[_DiskChange, ...]

    @classmethod
    def between(
        cls, vm: _ExistingVM, desired: _DesiredVM, managed_disks: dict[str, tuple[str, str]],
    ) -> _VMChanges:
        hardware = desired.disk_hardware or {}
        return cls(
            name=bool(desired.name and vm.name.lower() != desired.name.lower()),
            cores=desired.cores is not None and vm.cores != desired.cores,
            memory=_memory_differs(vm, desired),
            shares=(
                desired.balloon_shares is not None
                and (vm.balloon_shares or 1000) != desired.balloon_shares
            ),
            cpu=desired.cpu_type is not None and vm.cpu_type != desired.cpu_type,
            disks=tuple(
                _DiskChange(name, device, value, hardware[name])
                for name, (device, value) in managed_disks.items()
                if name in hardware
                and not _disk_hardware_matches(
                    value,
                    discard=hardware[name].discard,
                    ssd=hardware[name].ssd,
                    backup=hardware[name].backup,
                )
            ),
        )

    def set_options(self, desired: _DesiredVM) -> list[str]:
        """Return the ``qm set`` options that apply everything except disks."""

        options: list[str] = []
        if self.name:
            options += ["--name", shlex.quote(cast(str, desired.name))]
        if self.cores:
            options += ["--cores", str(desired.cores)]
        if self.memory:
            options += [
                "--memory", str(desired.memory_mib),
                "--balloon", str(desired.balloon_min_mib),
            ]
        if self.shares:
            options += ["--shares", str(desired.balloon_shares)]
        if self.cpu:
            options += ["--cpu", shlex.quote(cast(str, desired.cpu_type))]
        return options

    def applied_to(self, observed: _ExistingVM, desired: _DesiredVM) -> bool:
        """Return whether Proxmox kept every requested change."""

        remaining = _VMChanges.between(observed, desired, {})
        observed_disks = dict(observed.scsi_disks)
        return not (
            (self.name and remaining.name)
            or (self.cores and remaining.cores)
            or (self.memory and remaining.memory)
            or (self.shares and remaining.shares)
            or (self.cpu and remaining.cpu)
        ) and all(
            change.device in observed_disks
            and _disk_hardware_update_verified(
                change.value, observed_disks[change.device], **change.options,
            )
            for change in self.disks
        )


def _memory_differs(vm: _ExistingVM, desired: _DesiredVM) -> bool:
    return desired.memory_mib is not None and (
        vm.memory_mib != desired.memory_mib
        or vm.balloon_min_mib != desired.balloon_min_mib
    )


def _match_existing_vm(
    existing: list[_ExistingVM],
    node_ip: str,
    target_ip: str,
    desired_name: Optional[str],
    *,
    require_existing: bool,
    require_existing_name: bool,
    saved_existing_name: str | None,
) -> _ExistingVM | None:
    """Return the one VM at ``target_ip``, or None when the address is unused.

    A desired name owned by another VM is rejected before provisioning so a
    typo or copied setup command cannot create ambiguous duplicate names.
    """

    ip_matches = [vm for vm in existing if target_ip in vm.ipv4_addresses]
    if len(ip_matches) > 1:
        ids = ", ".join(str(vm.vmid) for vm in ip_matches)
        raise ProvisionError(
            f"Multiple VMs on {node_ip} are configured with IP {target_ip} "
            f"(VMIDs: {ids}); repair the duplicate addresses before provisioning"
        )

    name_matches = [
        vm
        for vm in existing
        if desired_name and vm.name.lower() == desired_name.lower()
    ]
    if not ip_matches:
        if name_matches:
            ids = ", ".join(str(vm.vmid) for vm in name_matches)
            raise ProvisionError(
                f"VM name '{desired_name}' already exists on {node_ip} "
                f"(VMIDs: {ids}) but is not configured with IP {target_ip}; "
                "choose a unique name or repair the existing VM explicitly"
            )
        if require_existing:
            raise ProvisionError(
                f"No VM matching saved name '{desired_name}' and IP {target_ip} "
                f"was found on Proxmox node {node_ip}. If it was deleted, run "
                f"basaltw rm {target_ip}, then repeat the full setup command to create it again"
            )
        return None

    matched = ip_matches[0]
    if saved_existing_name and matched.name.lower() not in {
        saved_existing_name.lower(), (desired_name or "").lower(),
    }:
        raise ProvisionError(
            f"VM {matched.vmid} at {target_ip} is named '{matched.name}', "
            f"expected saved name '{saved_existing_name}' or requested name '{desired_name}'"
        )
    conflicting_names = [vm for vm in name_matches if vm.vmid != matched.vmid]
    if conflicting_names:
        ids = ", ".join(str(vm.vmid) for vm in conflicting_names)
        raise ProvisionError(
            f"Cannot rename VM {matched.vmid} to '{desired_name}': that name is "
            f"already used on {node_ip} by VMID(s) {ids}"
        )
    if (
        require_existing_name
        and desired_name
        and matched.name.lower() != desired_name.lower()
    ):
        raise ProvisionError(
            f"VM {matched.vmid} at {target_ip} is named '{matched.name}', "
            f"expected saved name '{desired_name}'"
        )
    return matched


def _verify_existing_hardware(
    vm: _ExistingVM, desired: _DesiredVM, attachments: set[str], *, allow_managed_data_disks: bool,
) -> dict[str, tuple[str, str]]:
    """Check the VM's disks and bridge, and return its managed disks by name."""

    hardware, layout = desired.disk_hardware, desired.storage_layout
    if (
        hardware is not None
        and any(name != "root" for name in hardware)
        and not allow_managed_data_disks
    ):
        raise ProvisionError(
            "named VM data disks, caches, and swap disks are provisioning-only; "
            "refusing to adopt disks on an existing unsaved VM"
        )
    managed_disks = (
        _existing_managed_disks(vm, hardware, allow_missing=attachments)
        if hardware is not None
        else {}
    )
    if layout is not None:
        if hardware is None or set(layout) != set(hardware):
            raise ProvisionError("VM storage verification requires every declared disk")
        _verify_existing_storage_layout(
            vm, managed_disks, {name: layout[name] for name in managed_disks},
        )
    if desired.bridge is not None:
        _verify_existing_bridge(vm, desired.bridge)
    return managed_disks


def _required_power_action(
    vm: _ExistingVM,
    node_ip: str,
    target_ip: str,
    user: str,
    ssh_opts: StrList,
    *,
    start_existing: bool,
) -> str | None:
    """Return ``start`` or ``resume`` if the VM needs it, or None if it is reachable."""

    status = _ssh_run(node_ip, user, ssh_opts, f"qm status {vm.vmid}", dry_run=False)
    if status.returncode != 0:
        raise ProvisionError(
            f"Could not verify VM {vm.vmid} on {node_ip}: {command_error(status)}"
        )
    status_text = (status.stdout or "").strip()
    if status_text == "status: stopped" and start_existing:
        return "start"
    if status_text == "status: paused" and start_existing:
        return "resume"
    if status_text != "status: running":
        raise ProvisionError(
            f"VM {vm.vmid} is not reachable because it is not running; "
            "start or repair it before retrying provisioning"
        )

    probe = _ssh_run(
        node_ip,
        user,
        ssh_opts,
        f"timeout 3 bash -c '</dev/tcp/{shlex.quote(target_ip)}/22' && echo READY",
        dry_run=False,
    )
    reachable = probe.returncode == 0 and "READY" in (probe.stdout or "")
    if not reachable and not _guest_ssh_reachable_from_controller(target_ip):
        if not start_existing:
            raise ProvisionError(
                f"VM {vm.vmid} is configured with IP {target_ip} but is not "
                "reachable on SSH; repair it before retrying provisioning"
            )
        _wait_for_guest_ssh(
            target_ip, node_ip, user, ssh_opts, timeout=300, dry_run=False, label="VM",
        )
    return None


def _admit_memory(
    vm: _ExistingVM,
    desired: _DesiredVM,
    node_ip: str,
    user: str,
    ssh_opts: StrList,
    *,
    starting: bool,
    allow_memory_overcommit: bool,
) -> None:
    """Refuse a memory change or start that the host's budget cannot hold."""

    maximum_mib, minimum_mib = desired.memory_mib, desired.balloon_min_mib
    if starting:
        # A stopped destination is absent from the running-guest budget,
        # even when its saved hardware declaration has not changed.
        inspected = _ssh_run(node_ip, user, ssh_opts, f"qm config {vm.vmid}", dry_run=False)
        if inspected.returncode != 0:
            raise ProvisionError(
                f"Could not inspect memory before starting VM {vm.vmid}: "
                f"{command_error(inspected)}"
            )
        try:
            allocation = parse_guest_memory_config(
                inspected.stdout or "", guest_type="qemu", vmid=vm.vmid,
            )
        except ValueError as exc:
            raise ProvisionError(
                f"Could not inspect memory before starting VM {vm.vmid}: {exc}"
            ) from exc
        if maximum_mib is None:
            maximum_mib = allocation.maximum_mib
        if minimum_mib is None:
            minimum_mib = allocation.minimum_mib
    assert maximum_mib is not None
    assert minimum_mib is not None
    memory_floor_safe = _report_memory_capacity(
        node_ip=node_ip,
        user=user,
        ssh_opts=ssh_opts,
        proposed_minimum_mib=minimum_mib,
        proposed_maximum_mib=maximum_mib,
        replacing_vmid=vm.vmid,
    )
    _enforce_memory_floor(memory_floor_safe, allow_memory_overcommit)


def _attach_missing_disks(
    vm: _ExistingVM,
    desired: _DesiredVM,
    missing: list[str],
    node_ip: str,
    user: str,
    ssh_opts: StrList,
) -> tuple[_ExistingVM, dict[str, tuple[str, str]], list[str]]:
    """Create the missing data disks, then return the VM as Proxmox now reports it."""

    layout, hardware = desired.storage_layout, desired.disk_hardware
    assert layout is not None
    assert hardware is not None
    used_devices = {device for device, _value in vm.scsi_disks}
    available_devices = [
        f"scsi{index}"
        for index in range(1, 31)
        if f"scsi{index}" not in used_devices
    ]
    if len(available_devices) < len(missing):
        raise ProvisionError(
            f"VM {vm.vmid} has only {len(available_devices)} free "
            f"SCSI slot(s) for {len(missing)} requested disks: "
            + ", ".join(missing)
        )
    _preflight_data_disk_capacity([layout[name] for name in missing], node_ip, user, ssh_opts)

    attached: list[str] = []
    for name, device in zip(missing, available_devices):
        disk = layout[name]
        disk_value = _disk_hardware_value(
            f"{disk.pool}:{_parse_disk_size_gib(disk.size)}",
            discard=hardware[name].discard,
            ssd=hardware[name].ssd,
            backup=hardware[name].backup,
            serial=disk.serial,
        )
        attach = _ssh_run(
            node_ip, user, ssh_opts,
            f"qm set {vm.vmid} --{device} {shlex.quote(disk_value)}",
            dry_run=False,
        )
        if attach.returncode != 0:
            raise ProvisionError(
                f"Could not attach VM data disk '{name}' at "
                f"{device}: {command_error(attach)}"
            )
        attached.append(f"{name} ({device})")

    verify = _ssh_run(node_ip, user, ssh_opts, f"qm config {vm.vmid}", dry_run=False)
    if verify.returncode != 0:
        raise ProvisionError(
            f"Could not verify attached disks on VM {vm.vmid}: {command_error(verify)}"
        )
    observed = _parse_existing_vm(vm.vmid, verify.stdout or "")
    managed_disks = _existing_managed_disks(observed, hardware)
    _verify_existing_storage_layout(observed, managed_disks, layout)
    return observed, managed_disks, attached


def _apply_vm_changes(
    vm: _ExistingVM,
    desired: _DesiredVM,
    changes: _VMChanges,
    node_ip: str,
    user: str,
    ssh_opts: StrList,
) -> None:
    """Apply the changes and check that Proxmox kept them."""

    set_options = changes.set_options(desired)
    if set_options:
        update = _ssh_run(
            node_ip, user, ssh_opts,
            f"qm set {vm.vmid} {' '.join(set_options)}",
            dry_run=False,
        )
        if update.returncode != 0:
            raise ProvisionError(
                f"Failed to reconcile VM {vm.vmid} provider settings: {command_error(update)}"
            )
    for change in changes.disks:
        updated_value = _disk_hardware_value(change.value, **change.options)
        update = _ssh_run(
            node_ip, user, ssh_opts,
            f"qm set {vm.vmid} --{change.device} {shlex.quote(updated_value)}",
            dry_run=False,
        )
        if update.returncode != 0:
            raise ProvisionError(
                f"Failed to reconcile VM {vm.vmid} disk {change.device}: {command_error(update)}"
            )
    if set_options or changes.disks:
        verify = _ssh_run(node_ip, user, ssh_opts, f"qm config {vm.vmid}", dry_run=False)
        observed = _parse_existing_vm(vm.vmid, verify.stdout or "")
        if verify.returncode != 0 or not changes.applied_to(observed, desired):
            raise ProvisionError(
                f"Proxmox did not preserve the requested provider settings "
                f"for VM {vm.vmid}"
            )


def _power_on_vm(
    vm: _ExistingVM, action: str, node_ip: str, target_ip: str, user: str, ssh_opts: StrList,
) -> None:
    """Start or resume the VM and wait for SSH."""

    result = _ssh_run(node_ip, user, ssh_opts, f"qm {action} {vm.vmid}", dry_run=False)
    if result.returncode != 0:
        raise ProvisionError(
            f"Failed to {action} VM {vm.vmid} on {node_ip}: {command_error(result)}"
        )
    _wait_for_guest_ssh(
        target_ip, node_ip, user, ssh_opts, timeout=300, dry_run=False, label="VM",
    )
    verb = "Started" if action == "start" else "Resumed"
    print(f"  ✓ {verb} VM {vm.vmid} on {node_ip}")


def _print_vm_changes(
    vm: _ExistingVM,
    desired: _DesiredVM,
    changes: _VMChanges,
    attached: list[str],
    *,
    cold_started: bool,
) -> None:
    """Report what changed and which changes still need a guest restart."""

    if changes.name:
        print(
            f"  ✓ Renamed existing VM {vm.vmid} from "
            f"'{vm.name or '<unnamed>'}' to '{desired.name}'"
        )
    if changes.cores:
        print(
            f"  ✓ Reconfigured existing VM {vm.vmid} from "
            f"{vm.cores or 'an unspecified number of'} to {desired.cores} cores"
        )
        if not cold_started:
            print(
                f"  ⚠ VM {vm.vmid} is running; restart it for the vCPU "
                "change to take effect in the guest"
            )
    if changes.memory:
        previous_maximum = vm.memory_mib or "an unspecified maximum"
        previous_minimum = (
            vm.balloon_min_mib
            if vm.balloon_min_mib is not None
            else "an unspecified floor"
        )
        print(
            f"  ✓ Reconfigured existing VM {vm.vmid} memory from "
            f"{previous_maximum}/{previous_minimum} MiB max/floor to "
            f"{desired.memory_mib}/{desired.balloon_min_mib} MiB"
        )
        if vm.memory_mib != desired.memory_mib and not cold_started:
            print(
                f"  ⚠ VM {vm.vmid} is running; restart it if the guest "
                "does not observe the new memory maximum"
            )
    if changes.shares:
        print(
            f"  ✓ Reconfigured existing VM {vm.vmid} balloon shares from "
            f"{vm.balloon_shares or 1000} to {desired.balloon_shares}"
        )
    if changes.cpu:
        print(
            f"  ✓ Reconfigured existing VM {vm.vmid} CPU model from "
            f"{vm.cpu_type or 'the Proxmox default'} to {desired.cpu_type}"
        )
    if changes.disks:
        print(
            f"  ✓ Reconfigured {len(changes.disks)} managed disk(s) on VM "
            f"{vm.vmid}: {', '.join(change.describe() for change in changes.disks)}"
        )
    if attached:
        print(
            f"  ✓ Attached {len(attached)} managed data disk(s) to "
            f"VM {vm.vmid}: {', '.join(attached)}"
        )
    model_changed = changes.cpu or any(change.changes_model for change in changes.disks)
    if model_changed and not cold_started:
        print(
            f"  ⚠ VM {vm.vmid} is running; restart it for all hardware "
            "model changes to take effect in the guest"
        )


def _reconcile_existing_vm(
    node_ip: str,
    target_ip: str,
    desired_name: Optional[str],
    user: str,
    ssh_opts: StrList,
    *,
    desired_cores: Optional[int] = None,
    desired_memory_mib: Optional[int] = None,
    desired_balloon_min_mib: Optional[int] = None,
    desired_balloon_shares: Optional[int] = None,
    desired_cpu_type: Optional[str] = None,
    desired_disk_hardware: Optional[dict[str, VMDiskHardware]] = None,
    desired_storage_layout: Optional[dict[str, VMDataDisk]] = None,
    desired_bridge: Optional[str] = None,
    lifecycle_config: Optional[SetupConfig] = None,
    require_existing: bool = False,
    require_new: bool = False,
    require_existing_name: bool = False,
    saved_existing_name: str | None = None,
    start_existing: bool = False,
    allow_managed_data_disks: bool = False,
    attach_missing_data_disks: Optional[set[str]] = None,
    allow_memory_overcommit: bool = False,
) -> int | None:
    """Reuse the VM at ``target_ip`` and reconcile safe provider settings.

    Returns its VMID, or None when no VM uses the address. Everything that can
    refuse the VM runs before the first change to it.
    """

    desired = _DesiredVM(
        name=desired_name,
        cores=desired_cores,
        memory_mib=desired_memory_mib,
        balloon_min_mib=desired_balloon_min_mib,
        balloon_shares=desired_balloon_shares,
        cpu_type=_validate_cpu_type(desired_cpu_type) if desired_cpu_type is not None else None,
        disk_hardware=desired_disk_hardware,
        storage_layout=desired_storage_layout,
        bridge=desired_bridge,
    )
    attachments = set(attach_missing_data_disks or ())
    desired.validate(attachments)
    vm = _match_existing_vm(
        _find_existing_vms(node_ip, user, ssh_opts, target_ip, desired_name),
        node_ip,
        target_ip,
        desired_name,
        require_existing=require_existing,
        require_existing_name=require_existing_name,
        saved_existing_name=saved_existing_name,
    )
    if vm is None:
        return None
    if require_new:
        raise ProvisionError(f"Refusing to reuse VM {vm.vmid} at {target_ip} for a new guest")

    managed_disks = _verify_existing_hardware(
        vm, desired, attachments, allow_managed_data_disks=allow_managed_data_disks,
    )
    power_action = _required_power_action(
        vm, node_ip, target_ip, user, ssh_opts, start_existing=start_existing,
    )
    cold_started = power_action == "start"
    if cold_started or _memory_differs(vm, desired):
        _admit_memory(
            vm, desired, node_ip, user, ssh_opts,
            starting=cold_started, allow_memory_overcommit=allow_memory_overcommit,
        )

    attached: list[str] = []
    missing = [name for name in desired.storage_layout or {} if name not in managed_disks]
    if missing:
        vm, managed_disks, attached = _attach_missing_disks(
            vm, desired, missing, node_ip, user, ssh_opts,
        )
    changes = _VMChanges.between(vm, desired, managed_disks)
    _apply_vm_changes(vm, desired, changes, node_ip, user, ssh_opts)
    if power_action:
        _power_on_vm(vm, power_action, node_ip, target_ip, user, ssh_opts)
    _print_vm_changes(vm, desired, changes, attached, cold_started=cold_started)

    if lifecycle_config is not None:
        reconcile_guest_lifecycle(
            lifecycle_config, tool="qm", vmid=vm.vmid, node_ip=node_ip,
            user=user, ssh_opts=ssh_opts, ssh_run=_ssh_run,
        )
    print(f"  ✓ VM {vm.vmid} already exists and is reachable at IP {target_ip}")
    return vm.vmid



def ensure_vm_running(config: SetupConfig) -> int | None:
    """Start or resume a saved VM and return its verified VMID."""
    node_ip = config.hosted_node
    if not node_ip or not validate_host(node_ip):
        raise ProvisionError("Invalid Proxmox host")
    if not validate_username(config.hosted_user):
        raise ProvisionError("Invalid Proxmox username")
    if config.hosted_key:
        validate_filesystem_path(config.hosted_key, must_exist=False)
    target_ip = (
        str(ipaddress.ip_interface(config.static_ipv4).ip)
        if config.static_ipv4 else config.host
    )
    if not validate_ip_address(target_ip):
        raise ProvisionError("Invalid VM setup address")
    hostname = config.system_hostname or _build_guest_hostname(
        target_ip, config.friendly_name, default_prefix="vm",
    )
    if config.dry_run:
        print(
            f"[DRY RUN] Would verify VM {hostname} ({target_ip}) on {node_ip}, "
            "start or resume it if needed, and wait for SSH"
        )
        return
    ssh_opts = _ssh_opts(config.hosted_key)
    with guest_provisioning_locks(node_ip, target_ip, hostname):
        with remote_proxmox_locks(
            node_ip, config.hosted_user, ssh_opts,
            [f"address|{target_ip}", f"hostname|{hostname.lower()}"],
            wait=False, description=f"guest {hostname} ({target_ip})",
        ):
            with remote_proxmox_locks(
                node_ip, config.hosted_user, ssh_opts, ["guest-admission"],
                wait=True, description="guest memory admission",
            ):
                return _reconcile_existing_vm(
                    node_ip, target_ip, hostname, config.hosted_user, ssh_opts,
                    require_existing=True, require_existing_name=True,
                    start_existing=True,
                    allow_memory_overcommit=config.allow_memory_overcommit,
                )


def verify_vm_rebind_source_stopped(
    config: SetupConfig,
    *,
    dry_run: bool = False,
) -> None:
    """Refuse a provider rebind while the saved source VM can still run."""

    node_ip = cast(str, config.hosted_node)
    if dry_run:
        print(f"[DRY RUN] Would verify the saved VM is stopped or absent on {node_ip}")
        return

    target_ip = (
        str(ipaddress.ip_interface(config.static_ipv4).ip)
        if config.static_ipv4
        else config.host
    )
    desired_name = config.system_hostname or _build_guest_hostname(
        target_ip,
        config.friendly_name,
        default_prefix="vm",
    )
    ssh_opts = _ssh_opts(config.hosted_key)
    matches = [
        vm
        for vm in _find_existing_vms(node_ip, config.hosted_user, ssh_opts, target_ip, desired_name)
        if target_ip in vm.ipv4_addresses
        or vm.name.lower() == desired_name.lower()
    ]
    if len(matches) > 1:
        ids = ", ".join(str(vm.vmid) for vm in matches)
        raise ProvisionError(
            f"Saved source {node_ip} has multiple VMs matching {desired_name} / "
            f"{target_ip} (VMIDs: {ids})"
        )
    if not matches:
        print(f"  ✓ Saved source {node_ip} no longer contains the VM")
        return

    source = matches[0]
    status = _ssh_run(
        node_ip,
        config.hosted_user,
        ssh_opts,
        f"qm status {source.vmid}",
        dry_run=False,
    )
    if status.returncode != 0:
        detail = command_error(status)
        raise ProvisionError(
            f"Could not verify source VM {source.vmid} on {node_ip}: {detail}"
        )
    if "status: stopped" not in (status.stdout or ""):
        raise ProvisionError(
            f"Refusing provider rebind while source VM {source.vmid} on "
            f"{node_ip} is not stopped"
        )
    print(f"  ✓ Saved source VM {source.vmid} on {node_ip} is stopped")


def _resolve_image(
    config: SetupConfig,
    explicit: Optional[str],
) -> tuple[_ResolvedImage, CloudImage | None]:
    """Resolve the image source from ``--image`` or the catalog.

    Returns the resolved image reference plus the catalog entry that backed it
    (if any) for logging purposes.
    """
    if explicit:
        url, storage_ref = parse_image_argument(explicit)
        if storage_ref:
            return (
                _ResolvedImage(url=None, sha512=None, filename=None, storage_ref=storage_ref),
                None,
            )
        if url:
            filename = cloud_image_url_filename(url)
            sha512 = getattr(config, "vm_image_sha512", None)
            if not is_sha512_digest(sha512):
                raise ProvisionError(
                    "Custom VM image URLs require --image-sha512 with 128 hexadecimal characters"
                )
            return (
                _ResolvedImage(url=url, sha512=sha512.lower(), filename=filename, storage_ref=None),
                None,
            )
    image = resolve_cloud_image(config.container_base or "debian")
    return (
        _ResolvedImage(
            url=image["url"],
            sha512=image["sha512"],
            filename=image["filename"],
            storage_ref=None,
        ),
        image,
    )


def _iso_staging_filename(filename: str) -> str:
    """Return a Proxmox-compatible ISO-content name for a qcow2 source."""
    stem, _suffix = os.path.splitext(filename)
    return f"{stem}.img"


def _resolve_image_storage(
    pool_arg: Optional[str],
    node_ip: str,
    user: str,
    ssh_opts: StrList,
    *,
    dry_run: bool,
) -> tuple[str, str]:
    """Choose storage and content type for a downloaded VM image.

    Proxmox VE's file-based ``import`` content type is the native home for
    qcow2 sources.  Older or more restricted nodes may only expose ``iso``;
    in that case the source is staged with a valid ``.img`` volume name and
    still imported by content detection from its qcow2 data.
    """
    requested_pool = pool_arg or "auto"
    for content_type in ("import", "iso"):
        try:
            pool = _resolve_storage_pool(
                requested_pool,
                node_ip,
                user,
                ssh_opts,
                content_type,
                dry_run=dry_run,
                strict_content=True,
            )
        except ProvisionError:
            continue
        print(f"  ✓ Image source storage: {pool} ({content_type})")
        return pool, content_type

    if requested_pool == "auto":
        raise ProvisionError(
            "No active Proxmox storage supports VM image import; enable the "
            "'import' or 'iso' content type, or specify --image-storage STORAGE"
        )
    raise ProvisionError(
        f"Storage pool '{requested_pool}' does not support 'import' or 'iso' "
        "content; choose a file-based storage with --image-storage STORAGE"
    )


def _warn_zfs_swap_storage(
    disks: list[VMDataDisk],
    swap_disk_names: set[str],
    node_ip: str,
    user: str,
    ssh_opts: StrList,
) -> None:
    """Warn when a guest swap disk is allocated from a Proxmox ZFS pool."""

    checked: dict[str, str | None] = {}
    for disk in disks:
        if disk.name not in swap_disk_names:
            continue
        if disk.pool not in checked:
            result = _ssh_run(
                node_ip,
                user,
                ssh_opts,
                f"pvesh get /storage/{shlex.quote(disk.pool)} --output-format json",
                dry_run=False,
            )
            storage_type: str | None = None
            if result.returncode == 0:
                try:
                    payload = json.loads(result.stdout or "{}")
                except json.JSONDecodeError:
                    payload = {}
                if isinstance(payload, dict) and isinstance(payload.get("type"), str):
                    storage_type = payload["type"]
            checked[disk.pool] = storage_type
        if checked[disk.pool] == "zfspool":
            print(
                f"  ⚠ Swap disk '{disk.name}' uses ZFS pool '{disk.pool}'. This "
                "is guest block I/O, not host zvol swap, but heavy swapping can "
                "still increase ZFS I/O and memory pressure; this layout is not "
                "yet qualified by basaltwater."
            )


def _download_image_to_host(
    image: _ResolvedImage,
    storage_pool: str,
    storage_content: str,
    node_ip: str,
    user: str,
    ssh_opts: StrList,
    *,
    dry_run: bool,
) -> str:
    """Fetch ``image`` onto the Proxmox node; return the absolute remote path."""
    if not image.url or not image.filename:
        raise ProvisionError("Internal error: download requested without URL")
    if not is_sha512_digest(image.sha512):
        raise ProvisionError("A valid SHA-512 digest is required for downloaded VM images")
    if cloud_image_url_filename(image.url) != image.filename:
        raise ProvisionError("VM image staging filename does not match its URL")
    if storage_content not in {"import", "iso"}:
        raise ProvisionError(
            f"Unsupported VM image storage content type: {storage_content}"
        )
    staged_filename = (
        image.filename
        if storage_content == "import"
        else _iso_staging_filename(image.filename)
    )
    image_ref = f"{storage_pool}:{storage_content}/{staged_filename}"
    if dry_run:
        remote_dir = (
            "/var/lib/vz/import"
            if storage_content == "import"
            else "/var/lib/vz/template/iso"
        )
        remote_path = f"{remote_dir}/{staged_filename}"
    else:
        path_result = _ssh_run(
            node_ip,
            user,
            ssh_opts,
            f"pvesm path {shlex.quote(image_ref)}",
            dry_run=False,
        )
        remote_path = (path_result.stdout or "").strip()
        if path_result.returncode != 0 or not remote_path or not remote_path.startswith("/"):
            raise ProvisionError(
                f"Could not resolve image storage path for {image_ref}: "
                f"{command_error(path_result, 'pvesm path failed')}"
            )
    validate_filesystem_path(remote_path)
    remote_dir = remote_path.rsplit("/", 1)[0]

    if dry_run:
        print(f"  [DRY-RUN] Would verify or download cloud image at {remote_path}")
        return remote_path

    quoted_path = shlex.quote(remote_path)
    fetch = (
        "set -eu; "
        f"mkdir -p {shlex.quote(remote_dir)}; "
        f"verify() {{ printf '%s  %s\\n' {image.sha512.lower()} \"$1\" | sha512sum -c -; }}; "
        f"if [ -e {quoted_path} ] || [ -L {quoted_path} ]; then "
        f"test ! -L {quoted_path}; test -f {quoted_path}; verify {quoted_path}; "
        "else "
        f"partial=$(mktemp -- {shlex.quote(remote_path + '.part.XXXXXXXX')}); "
        "trap 'rm -f -- \"$partial\"' EXIT; "
        f"wget -q --https-only --show-progress -O \"$partial\" {shlex.quote(image.url)}; "
        "verify \"$partial\"; "
        f"mv -T -- \"$partial\" {quoted_path}; "
        "fi"
    )
    image_lock = hashlib.sha256(remote_path.encode("utf-8")).hexdigest()[:24]
    locked_fetch = shlex.join(
        [
            "flock",
            "--exclusive",
            f"/run/lock/basaltwater-image-{image_lock}.lock",
            "/bin/sh",
            "-c",
            fetch,
        ]
    )
    print(f"  Verifying or downloading cloud image at {remote_path}")
    result = _ssh_run(node_ip, user, ssh_opts, locked_fetch, timeout=1800)
    if result.returncode != 0:
        raise ProvisionError(
            f"Failed to stage cloud image on {node_ip}: "
            f"{command_error(result)}"
        )
    print("  ✓ SHA-512 verified")

    return remote_path


def _render_user_data(
    *,
    username: str,
    pubkey_contents: Optional[str],
    create_setup_user: bool = True,
    nopasswd: bool = False,
    no_sudo: bool = False,
) -> str:
    """Build a minimal cloud-init user-data document.

    Optionally creates ``username`` and installs the SSH key. An explicit
    ``nopasswd`` request also installs the managed sudo rule. The rest of
    Basaltwater setup runs over key-only root SSH. Bootstrap accounts retain
    locked passwords until target setup explicitly configures a password;
    standard users do not need a temporary passwordless bootstrap rule.
    """
    if no_sudo and nopasswd:
        raise ProvisionError("A restricted VM account cannot have passwordless sudo")
    if not validate_username(username):
        raise ProvisionError(f"Invalid VM setup username: {username!r}")
    normalized_pubkey = pubkey_contents.strip() if pubkey_contents else None
    if normalized_pubkey and any(
        ord(char) < 32 or ord(char) == 127 for char in normalized_pubkey
    ):
        raise ProvisionError(
            "SSH public key must be a single line without control characters"
        )
    pubkey_yaml = (
        "'" + normalized_pubkey.replace("'", "''") + "'"
        if normalized_pubkey
        else None
    )
    lines = [
        "#cloud-config",
        f"hostname: __HOSTNAME__",
        "manage_etc_hosts: true",
        "package_update: true",
        "packages:",
        "  - qemu-guest-agent",
        "write_files:",
        "  - path: /etc/modules-load.d/basaltwater-virtio-balloon.conf",
        "    permissions: '0644'",
        "    content: |",
        "      virtio_balloon",
        "  - path: /etc/cloud/cloud.cfg.d/99-basaltwater-instance.cfg",
        "    owner: root:root",
        "    permissions: '0644'",
        "    content: |",
        "      # Preserve this instance until explicitly prepared for cloning.",
        "      manual_cache_clean: true",
    ]
    if nopasswd and create_setup_user and username and username != "root":
        lines.extend([
            "  - path: /etc/sudoers.d/basaltwater-" + username,
            "    owner: root:root",
            "    permissions: '0440'",
            "    content: |",
            f"      {username} ALL=(ALL) NOPASSWD:ALL",
        ])
    lines.extend([
        "users:",
        "  - name: root",
        "    lock_passwd: true",
    ])
    if pubkey_yaml:
        lines.append("    ssh_authorized_keys:")
        lines.append(f"      - {pubkey_yaml}")
    if create_setup_user and username and username != "root":
        lines.append(f"  - name: {username}")
        # A bootstrap SSH session can outlive the later account setup.
        if not no_sudo:
            lines.append("    groups: sudo")
        lines.extend([
            "    shell: /bin/bash",
            "    lock_passwd: true",
        ])
        if pubkey_yaml:
            lines.append("    ssh_authorized_keys:")
            lines.append(f"      - {pubkey_yaml}")
    lines.append("ssh_pwauth: false")
    lines.extend([
        "runcmd:",
        "  - modprobe virtio_balloon",
        "  - systemctl enable --now qemu-guest-agent",
    ])
    lines.append("")
    return "\n".join(lines)


def _upload_user_data(
    user_data: str,
    hostname: str,
    storage_pool: str,
    node_ip: str,
    user: str,
    ssh_opts: StrList,
    *,
    dry_run: bool,
) -> Optional[str]:
    """Write the rendered user-data to a snippet on the node and return its path."""
    filename = f"basaltwater-{hostname}-{secrets.token_hex(8)}.yaml"
    snippet_ref = f"{storage_pool}:snippets/{filename}"
    if dry_run:
        return "/var/lib/vz/snippets/basaltwater-userdata.dryrun.yaml"

    rendered = user_data.replace("__HOSTNAME__", hostname)
    path_result = _ssh_run(
        node_ip,
        user,
        ssh_opts,
        f"pvesm path {shlex.quote(snippet_ref)}",
        dry_run=False,
    )
    remote_path = (path_result.stdout or "").strip()
    if path_result.returncode != 0 or not remote_path or not remote_path.startswith("/"):
        raise ProvisionError(
            f"Could not resolve snippet storage path for {snippet_ref}: "
            f"{command_error(path_result, 'pvesm path failed')}"
        )
    validate_filesystem_path(remote_path)
    if os.path.basename(remote_path) != filename or ".." in remote_path.split("/"):
        raise ProvisionError(f"Unexpected snippet storage path for {snippet_ref}")
    snippets_dir = remote_path.rsplit("/", 1)[0]
    proc = _ssh_run(
        node_ip,
        user,
        ssh_opts,
        f"mkdir -p {shlex.quote(snippets_dir)} && umask 077 && set -C && cat > {shlex.quote(remote_path)}",
        dry_run=False,
        input_data=rendered,
    )
    if proc.returncode != 0:
        raise ProvisionError(
            f"Failed to upload cloud-init user-data to {node_ip}: "
            f"{proc.stderr.strip() or 'unknown error'}"
        )
    return remote_path


def _detach_user_data(
    vmid: int, hostname: str, node_ip: str, user: str, ssh_opts: StrList,
) -> bool:
    """Verify the next boot configuration before removing the snippet."""
    result = _ssh_run(node_ip, user, ssh_opts, f"qm set {vmid} --delete cicustom")
    if result.returncode != 0:
        return False
    current = _ssh_run(node_ip, user, ssh_opts, f"qm config {vmid}")
    config_text = current.stdout or ""
    return (
        current.returncode == 0
        and f"name: {hostname}" in config_text.splitlines()
        and not re.search(r"^cicustom:", config_text, re.MULTILINE)
    )


def _destroy_vm_best_effort(
    vmid: int,
    node_ip: str,
    user: str,
    ssh_opts: StrList,
) -> bool:
    """Attempt failed provisioning cleanup and report confirmed destruction."""
    print(f"  ⚠ Cleaning up partially provisioned VM {vmid}")
    failures: list[str] = []
    for command in (
        f"qm stop {vmid} --skiplock 1",
        f"qm destroy {vmid} --purge 1 --skiplock 1",
    ):
        result = _ssh_run(node_ip, user, ssh_opts, command, dry_run=False)
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip()
            failures.append(f"{command}: {detail or f'exit {result.returncode}'}")
    if failures:
        print("  ⚠ VM cleanup incomplete; inspect the Proxmox guest before retrying:")
        for failure in failures:
            print(f"    {failure}")
    else:
        print(f"  ✓ Removed partially provisioned VM {vmid}")
    return result.returncode == 0


class _VMRemovedError(ProvisionError):
    """Creation failed after a confirmed rollback. The snippet can be removed."""


def _create_vm(
    *,
    vmid: int,
    target_ip: str,
    image_remote_path: Optional[str],
    storage_ref: Optional[str],
    memory_mb: int,
    balloon_min_mb: int,
    balloon_shares: int = 1000,
    cores: int,
    root_pool: str,
    disk_size_gib: int,
    data_disk_specs: list[VMDataDisk],
    cidr_prefix: str,
    bridge: str,
    gateway: str,
    nameservers: StrList,
    hostname: str,
    user_data_path: Optional[str],
    user_data_ref: Optional[str],
    graphical_console: bool,
    node_ip: str,
    user: str,
    ssh_opts: StrList,
    dry_run: bool = False,
    ipv6_cidr: Optional[str] = None,
    gateway6: Optional[str] = None,
    cpu_type: str = "host",
    disk_discard: bool = True,
    disk_ssd: bool = False,
    disk_hardware_settings: Optional[dict[str, VMDiskHardware]] = None,
    autostart: bool = True,
    startup: Optional[str] = None,
) -> bool:
    """Build, populate, and start the VM on ``node_ip``."""
    cpu_type = _validate_cpu_type(cpu_type)
    image_source = image_remote_path or storage_ref
    if not image_source:
        raise ProvisionError("No image source available to attach to VM disk")
    if image_remote_path:
        try:
            validate_filesystem_path(image_remote_path)
            if not os.path.isabs(image_remote_path):
                raise ValueError("the image path must be absolute")
        except ValueError as exc:
            raise ProvisionError(f"Invalid VM image path: {exc}") from exc
    if "," in image_source:
        raise ProvisionError("VM image sources cannot contain ',' in import-from syntax")
    ipconfig_parts = [
        f"ip={target_ip}/{cidr_prefix}",
        f"gw={gateway}",
    ]
    if ipv6_cidr:
        ipconfig_parts.append(f"ip6={ipv6_cidr}")
        if gateway6:
            ipconfig_parts.append(f"gw6={gateway6}")

    create_parts = [
        f"qm create {vmid}",
        f"--name {shlex.quote(hostname)}",
        f"--memory {memory_mb}",
        f"--balloon {balloon_min_mb}",
        f"--shares {balloon_shares}",
        f"--cores {cores}",
        f"--cpu {shlex.quote(cpu_type)}",
        "--ostype l26",
        "--scsihw virtio-scsi-single",
        "--serial0 socket",
        "--vga virtio" if graphical_console else "--vga serial0",
        # Filesystem freezing defaults on. The option name varies across PVE 9.
        "--agent enabled=1",
        "--rng0 source=/dev/urandom",
        (
            f"--net0 virtio,bridge={shlex.quote(bridge)}"
        ),
        f"--ipconfig0 {shlex.quote(','.join(ipconfig_parts))}",
        f"--nameserver {shlex.quote(' '.join(nameservers))}",
        f"--onboot {int(autostart)}",
    ]
    if startup is not None:
        create_parts.append(f"--startup {shlex.quote(startup)}")
    if user_data_ref:
        create_parts.append(f"--cicustom user={shlex.quote(user_data_ref)}")

    create_cmd = " ".join(create_parts)
    result = _ssh_run(node_ip, user, ssh_opts, create_cmd, dry_run=dry_run)
    if result.returncode != 0:
        raise ProvisionError(
            f"qm create {vmid} failed: "
            f"{command_error(result)}"
        )

    def creation_failure(message: str) -> ProvisionError:
        if not dry_run and _destroy_vm_best_effort(vmid, node_ip, user, ssh_opts):
            return _VMRemovedError(message)
        return ProvisionError(message)

    # import-from accepts an absolute image path or a storage reference and
    # attaches the allocated volume itself. Let the backend choose its format
    # and volume ID: directory storage includes a VMID directory and suffix,
    # unlike block-backed pools such as LVM-thin.
    disk_volume = f"{root_pool}:0,import-from={image_source}"

    default_hardware = VMDiskHardware("root", disk_discard, disk_ssd, True)
    root_hardware = (disk_hardware_settings or {}).get(
        "root",
        default_hardware,
    )
    root_disk_value = _disk_hardware_value(
        disk_volume,
        discard=root_hardware.discard,
        ssd=root_hardware.ssd,
        backup=root_hardware.backup,
    )
    set_cmd = (
        f"qm set {vmid} "
        f"--scsi0 {shlex.quote(root_disk_value)} "
        f"--ide2 {shlex.quote(root_pool)}:cloudinit "
        f"--boot order=scsi0"
    )
    set_result = _ssh_run(node_ip, user, ssh_opts, set_cmd, dry_run=dry_run)
    if set_result.returncode != 0:
        raise creation_failure(
            f"qm set for VM {vmid} failed: "
            f"{command_error(set_result)}"
        )

    if dry_run:
        _ssh_run(
            node_ip, user, ssh_opts,
            vm_disk_resize_command(vmid, "scsi0", f"{disk_size_gib}G"),
            dry_run=True,
        )
    else:
        try:
            resize_vm_disk(
                vmid, "scsi0", f"{disk_size_gib}G",
                lambda command, *, timeout: _ssh_run(
                    node_ip, user, ssh_opts, command, timeout=timeout
                ),
            )
        except ProxmoxTaskError as exc:
            if exc.uncertain:
                raise ProvisionError(
                    f"{exc} VM {vmid} and any referenced snippet were preserved for inspection."
                ) from exc
            raise creation_failure(str(exc)) from exc

    if data_disk_specs:
        attach_options: list[str] = []
        for index, disk in enumerate(data_disk_specs, 1):
            data_size_gib = _parse_disk_size_gib(disk.size)
            hardware = (disk_hardware_settings or {}).get(
                disk.name,
                VMDiskHardware(disk.name, disk_discard, disk_ssd, True),
            )
            # For a newly allocated volume, qm's STORAGE:SIZE syntax takes a bare
            # GiB count. A suffix such as ``32G`` is parsed as an existing LVM
            # volume name instead of a requested size.
            disk_option = _disk_hardware_value(
                f"{disk.pool}:{data_size_gib}",
                discard=hardware.discard,
                ssd=hardware.ssd,
                backup=hardware.backup,
                serial=disk.serial,
            )
            attach_options.append(f"--scsi{index} {shlex.quote(disk_option)}")
        attach_result = _ssh_run(
            node_ip,
            user,
            ssh_opts,
            f"qm set {vmid} {' '.join(attach_options)}",
            dry_run=dry_run,
        )
        if attach_result.returncode != 0:
            if len(data_disk_specs) == 1:
                raise creation_failure(
                    f"Could not attach VM data disk '{data_disk_specs[0].name}' at scsi1: "
                    f"{command_error(attach_result)}"
                )
            disk_names = ", ".join(disk.name for disk in data_disk_specs)
            raise creation_failure(
                f"Could not attach VM data disks ({disk_names}): "
                f"{command_error(attach_result)}"
            )

    if data_disk_specs and not dry_run:
        config_result = _ssh_run(
            node_ip,
            user,
            ssh_opts,
            f"qm config {vmid}",
            dry_run=False,
        )
        config_text = config_result.stdout or ""
        if config_result.returncode != 0 or any(
            not re.search(
                rf"^scsi{index}: .*serial={re.escape(disk.serial)}(?:,|$)",
                config_text,
                flags=re.MULTILINE,
            )
            for index, disk in enumerate(data_disk_specs, 1)
        ):
            raise creation_failure(
                f"Proxmox did not preserve the declared data-disk identities for VM {vmid}"
            )

    start_result = _ssh_run(
        node_ip, user, ssh_opts, f"qm start {vmid}", dry_run=dry_run
    )
    if start_result.returncode != 0:
        raise creation_failure(
            f"qm start {vmid} failed: "
            f"{command_error(start_result)}"
        )

    print(f"  ✓ VM {vmid} created and started ({hostname}, {target_ip})")
    return True


def _wait_for_guest_agent(
    vmid: int,
    node_ip: str,
    user: str,
    ssh_opts: StrList,
    *,
    timeout: int = 180,
    poll_interval: int = 5,
    dry_run: bool = False,
) -> None:
    """Wait for qemu-guest-agent while cloud-init finishes guest setup."""
    if dry_run:
        print(f"  [DRY-RUN] Would wait for qemu-guest-agent in VM {vmid}")
        return

    print(
        "  Waiting for qemu-guest-agent "
        "(cloud-init may take a few minutes to install and start it)..."
    )
    deadline = time.time() + timeout
    attempts = 0
    progress_interval = max(1, 30 // max(1, poll_interval))
    while time.time() < deadline:
        attempts += 1
        result = _ssh_run(
            node_ip,
            user,
            ssh_opts,
            f"qm agent {vmid} ping",
            dry_run=False,
            quiet=True,
        )
        if result.returncode == 0:
            print("  ✓ qemu-guest-agent is responding")
            return
        if attempts % progress_interval == 0:
            elapsed = min(timeout, int(timeout - max(0, deadline - time.time())))
            print(
                "  Still waiting for qemu-guest-agent "
                f"({elapsed}s elapsed; cloud-init may still be completing)..."
            )
        sleep_interval = min(poll_interval, 2) if attempts <= 3 else poll_interval
        time.sleep(sleep_interval)

    print(
        "  ⚠ qemu-guest-agent was not ready after "
        f"{timeout}s; setup still requires verified cloud-init and SSH identity"
    )


def _verify_cloud_init_bootstrap(
    vmid: int,
    node_ip: str,
    user: str,
    ssh_opts: StrList,
) -> None:
    """Require completed initialization and a persistent instance-cache guard."""
    # PVE hashes user-data into the NoCloud instance ID. Removing cicustom
    # changes that ID; trust this guest's cache before allowing detachment.
    guest_command = (
        "timeout 180 cloud-init status --wait --long && "
        "grep -qxF 'manual_cache_clean: true' "
        "/etc/cloud/cloud.cfg.d/99-basaltwater-instance.cfg"
    )
    result = _ssh_run(
        node_ip,
        user,
        ssh_opts,
        shlex.join([
            "qm", "guest", "exec", str(vmid), "--timeout", "190",
            "--synchronous", "1", "--", "/bin/sh", "-c", guest_command,
        ]),
        dry_run=False,
        timeout=210,
    )
    try:
        status = json.loads(result.stdout or "{}")
    except (TypeError, ValueError):
        status = None
    if (
        result.returncode != 0
        or not isinstance(status, dict)
        or status.get("exited") != 1
        or status.get("exitcode") != 0
    ):
        detail = (result.stderr or result.stdout or "").strip()
        raise ProvisionError(
            f"Could not verify cloud-init completion and instance protection "
            f"in VM {vmid}: {detail or 'missing guest completion status'}"
        )
    print("  ✓ Cloud-init completed with persistent instance protection")


def provision_vm(
    config: SetupConfig,
    *,
    image: Optional[str] = None,
    allow_existing_data_disks: bool = False,
    require_existing_vm: bool = False,
    require_new_vm: bool = False,
    require_existing_name: bool = False,
    saved_existing_name: str | None = None,
    start_existing_vm: bool = True,
    verify_existing_bridge: bool = False,
    verify_existing_storage: bool = False,
    attach_missing_data_disks: Optional[set[str]] = None,
) -> int | None:
    """Reserve this guest identity and return the newly created VMID, or None on dry run."""
    if require_new_vm and require_existing_vm:
        raise ValueError("A VM cannot be both new and existing")
    call_options = {
        "image": image,
        "allow_existing_data_disks": allow_existing_data_disks,
        "require_existing_vm": require_existing_vm,
        "require_new_vm": require_new_vm,
        "require_existing_name": require_existing_name,
        "saved_existing_name": saved_existing_name,
        "start_existing_vm": start_existing_vm,
        "verify_existing_bridge": verify_existing_bridge,
        "verify_existing_storage": verify_existing_storage,
        "attach_missing_data_disks": attach_missing_data_disks,
    }
    if config.dry_run:
        return _provision_vm_locked(config, **call_options)
    node_ip = cast(str, config.hosted_node)
    static_ipv4 = ipaddress.ip_interface(config.static_ipv4) if config.static_ipv4 else None
    target_ip = str(static_ipv4.ip) if static_ipv4 else config.host
    hostname = config.system_hostname or _build_guest_hostname(
        target_ip,
        config.friendly_name,
        default_prefix="vm",
    )
    with guest_provisioning_locks(node_ip, target_ip, hostname):
        with remote_proxmox_locks(
            node_ip,
            config.hosted_user,
            _ssh_opts(config.hosted_key),
            [f"address|{target_ip}", f"hostname|{hostname.lower()}"],
            wait=False,
            description=f"guest {hostname} ({target_ip})",
        ):
            return _provision_vm_locked(config, **call_options)


def _provision_vm_locked(
    config: SetupConfig,
    *,
    image: Optional[str] = None,
    allow_existing_data_disks: bool = False,
    require_existing_vm: bool = False,
    require_new_vm: bool = False,
    require_existing_name: bool = False,
    saved_existing_name: str | None = None,
    start_existing_vm: bool = True,
    verify_existing_bridge: bool = False,
    verify_existing_storage: bool = False,
    attach_missing_data_disks: Optional[set[str]] = None,
) -> int | None:
    """Orchestrate Proxmox VM provisioning.

    Args:
        config: SetupConfig with hosted_node, container_memory, container_storage, etc.
        image: Optional override; either an http(s) URL or a Proxmox storage
            reference like ``local:import/foo.qcow2``.
        allow_existing_data_disks: Permit reconciliation of named disks only
            when the caller has matched this guest to saved provisioning state.
        require_existing_vm: Refuse to create a replacement when rebind lookup fails.
        require_new_vm: Refuse to change or start an existing VM at the requested address.
        require_existing_name: Require an existing VM to retain the saved name.
        saved_existing_name: Verify the saved or explicitly requested name before reconciling.
        start_existing_vm: Start or resume a verified existing VM and wait for SSH.
        verify_existing_bridge: Require an existing VM's net0 bridge to match.
        verify_existing_storage: Require existing disks to match declared pools.
        attach_missing_data_disks: Exact named data disks that may be created on
            a saved existing VM when their managed identities are absent.

    Raises:
        VMAlreadyExists: if a VM with the target IP already exists on the node.
        ProvisionError: on any provisioning failure.
    """
    node_ip = cast(str, config.hosted_node)
    memory_str = cast(str, config.container_memory)
    storage_specs = cast(NestedStrList, config.container_storage)
    user: str = config.hosted_user
    static_ipv4 = ipaddress.ip_interface(config.static_ipv4) if config.static_ipv4 else None
    if static_ipv4 is not None and not isinstance(static_ipv4, ipaddress.IPv4Interface):
        raise ProvisionError("VM provisioning requires an IPv4 setup target")
    target_ip = str(static_ipv4.ip) if static_ipv4 else config.host
    ssh_opts = _ssh_opts(config.hosted_key)
    dry_run = config.dry_run

    root_spec: Optional[StrList] = None
    for spec in storage_specs or []:
        if spec and spec[0] == "root":
            root_spec = list(spec)
            break
    if not root_spec or len(root_spec) < 3:
        raise ProvisionError("Missing root storage specification (--storage root POOL AMOUNT)")
    root_pool_arg, disk_amount = root_spec[1], root_spec[2]
    declared_data_disks = data_disks(config)

    memory_mb = _parse_memory_mb(memory_str)
    balloon_min_mb = (
        _parse_memory_mb(config.vm_balloon_min)
        if config.vm_balloon_min
        else memory_mb
    )
    balloon_shares = getattr(config, "vm_balloon_shares", 1000)
    disk_size_gib = _parse_disk_size_gib(disk_amount)
    cpu_type = _validate_cpu_type(getattr(config, "vm_cpu_type", "host"))
    disk_discard = getattr(config, "vm_disk_discard", True)
    disk_ssd = getattr(config, "vm_disk_ssd", False)
    disk_hardware_settings = disk_hardware(config)

    hostname = config.system_hostname or _build_guest_hostname(
        target_ip,
        config.friendly_name,
        default_prefix="vm",
    )

    resolved, catalog_entry = _resolve_image(config, image)
    graphical_console = _needs_graphical_console(config, catalog_entry)

    needs_public_key = not dry_run and not require_existing_vm
    pub_path = _resolve_public_key_path(config.ssh_key) if needs_public_key else None
    pubkey_contents: Optional[str] = None
    if needs_public_key:
        if not pub_path:
            raise ProvisionError(
                "VM provisioning requires a readable SSH private key with a matching .pub file"
            )
        pubkey_contents = read_guest_public_key(
            pub_path, setup_user=None if has_home_mount(config) else config.username,
        )

    if dry_run:
        print("[DRY RUN] Would provision Proxmox VM:")
        if attach_missing_data_disks:
            print(
                "  Existing VM storage extension: attach "
                + ", ".join(sorted(attach_missing_data_disks))
            )
        if require_existing_name:
            print(
                "  Existing VM rebind: require and verify the destination, then "
                "start it if stopped"
            )
        elif verify_existing_bridge or verify_existing_storage:
            print(
                "  Existing VM verification: require the saved guest and "
                "verify its declared provider layout"
            )
        if require_new_vm:
            print("  Existing VMs: refuse reuse")
        elif start_existing_vm:
            print("  Existing VMs: start or resume if needed and wait for SSH")
        print(f"  Proxmox node: {node_ip}")
        print(f"  Target IP: {target_ip}")
        if config.static_ipv6:
            print(f"  Static IPv6: {config.static_ipv6}")
        if config.network_gateway4:
            print(f"  IPv4 gateway: {config.network_gateway4}")
        else:
            print("  IPv4 gateway: auto-detect from selected Proxmox bridge")
        if config.network_gateway6:
            print(f"  IPv6 gateway: {config.network_gateway6}")
        if config.network_dns:
            print(f"  DNS servers: {', '.join(config.network_dns)}")
        else:
            print("  DNS servers: auto-detect from Proxmox node")
        print(f"  Hostname: {hostname}")
        print_guest_lifecycle(config)
        print(f"  Memory: {memory_mb} MiB")
        if balloon_min_mb < memory_mb:
            print(f"  Balloon minimum: {balloon_min_mb} MiB (dynamic)")
            print(f"  Balloon shares: {balloon_shares} (relative priority)")
        else:
            print(f"  Balloon minimum: {balloon_min_mb} MiB (fixed allocation)")
        print(f"  Cores: {config.container_cores}")
        print(f"  CPU model: {cpu_type}")
        print(
            "  Disk hint defaults: "
            f"discard={'on' if disk_discard else 'off'}, "
            f"SSD={'on' if disk_ssd else 'off'}, "
            f"backup={'on' if getattr(config, 'vm_disk_backup', True) else 'off'}"
        )
        print(
            "  Console: "
            + ("VirtIO-GPU + serial" if graphical_console else "serial")
        )
        root_hardware = disk_hardware_settings["root"]
        print(
            f"  Root storage: {root_pool_arg} ({disk_size_gib}G, "
            f"discard={'on' if root_hardware.discard else 'off'}, "
            f"SSD={'on' if root_hardware.ssd else 'off'}, "
            f"backup={'on' if root_hardware.backup else 'off'})"
        )
        for index, disk in enumerate(declared_data_disks, 1):
            hardware = disk_hardware_settings[disk.name]
            print(
                f"  Data storage {disk.name}: {disk.pool} "
                f"({_parse_disk_size_gib(disk.size)}G, scsi{index}, "
                f"serial={disk.serial}, "
                f"discard={'on' if hardware.discard else 'off'}, "
                f"SSD={'on' if hardware.ssd else 'off'}, "
                f"backup={'on' if hardware.backup else 'off'})"
            )
        if catalog_entry:
            print(f"  Image (catalog): {catalog_entry['codename']} {catalog_entry['snapshot']} → {catalog_entry['filename']}")
        elif resolved.storage_ref:
            print(f"  Image (storage ref): {resolved.storage_ref}")
        else:
            print(f"  Image (URL): {resolved.url}")
        if not resolved.storage_ref:
            print(
                "  Image source storage: "
                f"{config.vm_image_storage or 'auto (import, then iso fallback)'}"
            )
        return

    print(f"  Hostname: {hostname}")

    bridge = auto_detect_bridge(
        node_ip,
        user,
        config.hosted_key,
        preferred_bridge=getattr(config, "hosted_bridge", None),
    )
    if static_ipv4 is None:
        raise ProvisionError("VM provisioning requires an IPv4 setup target")
    gateway = config.network_gateway4 or _get_guest_gateway(
        node_ip,
        user,
        ssh_opts,
        bridge,
        static_ipv4,
    )
    nameservers = list(config.network_dns or _get_host_nameservers(
        node_ip,
        user,
        ssh_opts,
        bridge=bridge,
        fallback_gateway=gateway,
    ))
    config.hosted_bridge = bridge
    config.network_gateway4 = gateway
    config.network_dns = nameservers
    cidr_prefix = (
        str(static_ipv4.network.prefixlen)
        if static_ipv4
        else _get_bridge_prefix_length(node_ip, user, ssh_opts, bridge)
    )

    with proxmox_storage_content_cache():
        verified_storage_layout: Optional[dict[str, VMDataDisk]] = None
        resolved_root_pool: Optional[str] = None
        resolved_data_disks: Optional[list[VMDataDisk]] = None
        if verify_existing_storage:
            resolved_root_pool = _resolve_storage_pool(
                root_pool_arg,
                node_ip,
                user,
                ssh_opts,
                "images",
            )
            resolved_data_disks = [
                VMDataDisk(
                    disk.name,
                    _resolve_storage_pool(
                        disk.pool,
                        node_ip,
                        user,
                        ssh_opts,
                        "images",
                        strict_content=True,
                    ),
                    disk.size,
                )
                for disk in declared_data_disks
            ]
            verified_storage_layout = {
                "root": VMDataDisk("root", resolved_root_pool, disk_amount),
                **{disk.name: disk for disk in resolved_data_disks},
            }
            config.container_storage = _storage_specs_with_resolved_pools(
                storage_specs,
                resolved_root_pool,
                resolved_data_disks,
            )
            storage_specs = cast(NestedStrList, config.container_storage)

        with remote_proxmox_locks(
            node_ip,
            user,
            ssh_opts,
            ["guest-admission"],
            wait=True,
            description="guest capacity admission",
        ):
            existing_vmid = _reconcile_existing_vm(
                node_ip,
                target_ip,
                hostname,
                user,
                ssh_opts,
                desired_cores=config.container_cores,
                desired_memory_mib=memory_mb,
                desired_balloon_min_mib=balloon_min_mb,
                desired_balloon_shares=balloon_shares,
                desired_cpu_type=cpu_type,
                desired_disk_hardware=disk_hardware_settings,
                desired_storage_layout=verified_storage_layout,
                desired_bridge=bridge if verify_existing_bridge else None,
                lifecycle_config=config,
                require_existing=require_existing_vm,
                require_new=require_new_vm,
                require_existing_name=require_existing_name,
                saved_existing_name=saved_existing_name,
                start_existing=start_existing_vm,
                allow_managed_data_disks=allow_existing_data_disks,
                attach_missing_data_disks=attach_missing_data_disks,
                allow_memory_overcommit=getattr(
                    config,
                    "allow_memory_overcommit",
                    False,
                ),
            )
        if existing_vmid:
            raise VMAlreadyExists(
                f"VM with IP {target_ip} already exists on {node_ip}", vmid=existing_vmid,
            )

        require_amd64_guest_host(node_ip, user, ssh_opts, ssh_run=_ssh_run)
        require_unused_guest_address(target_ip, node_ip, user, ssh_opts)

        root_pool = resolved_root_pool or _resolve_storage_pool(
            root_pool_arg, node_ip, user, ssh_opts, "images"
        )
        if resolved_data_disks is None:
            resolved_data_disks = [
                VMDataDisk(
                    disk.name,
                    _resolve_storage_pool(
                        disk.pool,
                        node_ip,
                        user,
                        ssh_opts,
                        "images",
                        strict_content=True,
                    ),
                    disk.size,
                )
                for disk in declared_data_disks
            ]
        from lib.swap_config import swap_device_disk_names

        _warn_zfs_swap_storage(
            resolved_data_disks,
            swap_device_disk_names(config),
            node_ip,
            user,
            ssh_opts,
        )
        config.container_storage = _storage_specs_with_resolved_pools(
            storage_specs,
            root_pool,
            resolved_data_disks,
        )
        snippet_pool = _resolve_storage_pool(
            "auto", node_ip, user, ssh_opts, "snippets"
        )

        if resolved.url:
            image_pool, image_content = _resolve_image_storage(
                config.vm_image_storage,
                node_ip,
                user,
                ssh_opts,
                dry_run=dry_run,
            )
            image_remote_path = _download_image_to_host(
                resolved,
                image_pool,
                image_content,
                node_ip,
                user,
                ssh_opts,
                dry_run=dry_run,
            )
            storage_ref: Optional[str] = None
        else:
            image_remote_path = None
            storage_ref = resolved.storage_ref
            if storage_ref:
                if not is_local_image_ref(storage_ref):
                    raise ProvisionError(
                        f"Invalid --image storage ref: {storage_ref}; expected "
                        "STORAGE:import/FILE or STORAGE:iso/FILE"
                    )

    user_data = _render_user_data(
        username=config.username, pubkey_contents=pubkey_contents,
        create_setup_user=not has_home_mount(config),
        nopasswd=config.nopasswd,
        no_sudo=bool(config.no_sudo or config.harden_agent),
    )
    user_data_path: Optional[str] = None
    vm_started = False
    vm_removed = False
    provision_complete = False

    try:
        with remote_proxmox_locks(
            node_ip,
            user,
            ssh_opts,
            ["guest-admission"],
            wait=True,
            description="guest capacity admission",
        ):
            memory_floor_safe = _report_memory_capacity(
                node_ip=node_ip,
                user=user,
                ssh_opts=ssh_opts,
                proposed_minimum_mib=balloon_min_mb,
                proposed_maximum_mib=memory_mb,
            )
            _enforce_memory_floor(
                memory_floor_safe,
                getattr(config, "allow_memory_overcommit", False),
            )
            _preflight_data_disk_capacity(
                resolved_data_disks,
                node_ip,
                user,
                ssh_opts,
            )
            vmid = _get_next_vmid(node_ip, user, ssh_opts)
            # Stage per-guest cloud-init only after capacity and VMID checks.
            user_data_path = _upload_user_data(
                user_data, hostname, snippet_pool, node_ip, user, ssh_opts, dry_run=dry_run
            )
            user_data_ref = (
                f"{snippet_pool}:snippets/{os.path.basename(user_data_path)}"
                if user_data_path
                else None
            )
            create_kwargs = {
                "vmid": vmid,
                "target_ip": target_ip,
                "image_remote_path": image_remote_path,
                "storage_ref": storage_ref,
                "memory_mb": memory_mb,
                "balloon_min_mb": balloon_min_mb,
                "balloon_shares": balloon_shares,
                "cores": config.container_cores,
                "root_pool": root_pool,
                "disk_size_gib": disk_size_gib,
                "data_disk_specs": resolved_data_disks,
                "cidr_prefix": cidr_prefix,
                "bridge": bridge,
                "gateway": gateway,
                "nameservers": nameservers,
                "hostname": hostname,
                "user_data_path": user_data_path,
                "user_data_ref": user_data_ref,
                "graphical_console": graphical_console,
                "node_ip": node_ip,
                "user": user,
                "ssh_opts": ssh_opts,
                "dry_run": dry_run,
                "ipv6_cidr": config.static_ipv6,
                "gateway6": config.network_gateway6,
                "cpu_type": cpu_type,
                "disk_discard": disk_discard,
                "disk_ssd": disk_ssd,
                "disk_hardware_settings": disk_hardware_settings,
                "autostart": config.guest_autostart is not False,
                "startup": guest_startup(config),
            }
            vmid = _create_with_vmid_retry(
                _create_vm,
                lambda: _get_next_vmid(node_ip, user, ssh_opts),
                create_kwargs,
            )
        vm_started = True
        _wait_for_guest_agent(
            vmid,
            node_ip,
            user,
            ssh_opts,
            dry_run=dry_run,
        )
        # Cloud-init takes longer than LXC startup; bump the timeout.
        _wait_for_guest_ssh(
            target_ip,
            node_ip,
            user,
            ssh_opts,
            timeout=300,
            dry_run=dry_run,
            label="VM",
        )
        _verify_cloud_init_bootstrap(vmid, node_ip, user, ssh_opts)
        enroll_provisioned_guest_host_keys(
            target_ip,
            node_ip,
            user,
            ssh_opts,
            tool="qm",
            vmid=vmid,
            dry_run=dry_run,
            new_guest=True,
        )
        provision_complete = True
    except _VMRemovedError:
        vm_removed = True
        raise
    except Exception:
        if vm_started and not dry_run:
            vm_removed = _destroy_vm_best_effort(vmid, node_ip, user, ssh_opts)
        raise
    finally:
        # Detach custom cloud-init before deleting its snippet. Leaving a
        # cicustom reference to a removed file breaks later cloud-init updates,
        # migration, and some clone workflows.
        if user_data_path and not dry_run:
            try:
                if vm_removed or (
                    provision_complete and _detach_user_data(vmid, hostname, node_ip, user, ssh_opts)
                ):
                    removed = _ssh_run(node_ip, user, ssh_opts, f"rm -f {shlex.quote(user_data_path)}")
                    if removed.returncode:
                        print(f"  ⚠ Could not remove detached cloud-init snippet {user_data_path}")
                else:
                    print(
                        "  ⚠ Could not confirm snippet detachment or VM removal. "
                        f"Preserving potentially referenced cloud-init snippet {user_data_path}"
                    )
            except (OSError, subprocess.SubprocessError):
                # Do not hide the provisioning result or retry an uncertain mutation.
                print(f"  ⚠ Cloud-init snippet cleanup uncertain. Inspect {user_data_path}")

    reconcile_guest_lifecycle(
        config, tool="qm", vmid=vmid, node_ip=node_ip,
        user=user, ssh_opts=ssh_opts, ssh_run=_ssh_run,
    )
    return vmid

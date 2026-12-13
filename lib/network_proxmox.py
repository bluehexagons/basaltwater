"""Proxmox adapters for the generic network inventory."""

from __future__ import annotations

import ipaddress
import re
import subprocess
from dataclasses import dataclass
from typing import Optional

from lib.network_inventory import (
    NetworkHost,
    NetworkProfile,
    NetworkSubnet,
    edit_network_profile,
    find_network_profile,
)
from lib.proxmox_hosts import ProxmoxHost, load_proxmox_hosts
from lib.validation import (
    validate_network_cidr, validate_network_ip, validate_network_name, validate_network_vlan_id,
)
from lib.proxmox_manage import (
    ContainerInfo,
    ProxmoxManageError,
    get_container_config,
    list_containers,
)


@dataclass
class ProxmoxImportResult:
    """Summary of importing registered Proxmox hosts into a network profile."""

    profile: NetworkProfile
    imported_hosts: list[NetworkHost]
    control_plane_added: list[str]
    skipped_hosts: list[str]


@dataclass
class ProxmoxGuestNetworkImportResult:
    """Summary of importing guest networks from Proxmox guest configs."""

    profile: NetworkProfile
    imported_networks: list[str]
    imported_subnets: list[NetworkSubnet]
    scanned_guests: int
    skipped_guests: list[str]


_CONFIG_IP_RE = re.compile(r"(?:^|,)\s*ip=([^,\s]+)")
_CONFIG_VLAN_RE = re.compile(r"(?:^|,)\s*(?:tag|vlan)=([^,]*)")
_SCAN_ERRORS = (ProxmoxManageError, OSError, subprocess.TimeoutExpired)


def _scan_error(exc: Exception) -> str:
    # TimeoutExpired includes the full SSH command and identity path.
    if isinstance(exc, subprocess.TimeoutExpired):
        return "guest scan timed out"
    return str(exc)


def import_registered_proxmox_hosts(
    profile_name: str,
    workspace: Optional[str] = None,
    *,
    targets: Optional[list[str]] = None,
    tags: Optional[list[str]] = None,
    include_control_plane: bool = True,
) -> ProxmoxImportResult:
    """Import registered Proxmox nodes into a generic network profile.

    The import is idempotent: Proxmox-sourced host records are replaced when
    they match by name or ``profile_ref``. Address-only collisions and
    non-Proxmox records are not overwritten; those conflicts are reported as
    skipped hosts.
    """

    proxmox_hosts = _load_selected_proxmox_hosts(
        workspace,
        targets=targets,
        tags=tags,
    )

    imported: list[NetworkHost] = []
    skipped: list[str] = []
    control_added: list[str] = []

    with edit_network_profile(profile_name, workspace, create=True) as profile:
        for proxmox_host in proxmox_hosts:
            network_host = _network_host_from_proxmox(proxmox_host)
            if not _upsert_proxmox_network_host(profile, network_host):
                skipped.append(proxmox_host.name)
                continue
            imported.append(network_host)
            if (
                include_control_plane
                and network_host.address not in profile.control_plane
            ):
                profile.control_plane.append(network_host.address)
                control_added.append(network_host.address)

    return ProxmoxImportResult(
        profile=profile,
        imported_hosts=imported,
        control_plane_added=control_added,
        skipped_hosts=skipped,
    )


def import_proxmox_guest_networks(
    profile_name: str,
    workspace: Optional[str] = None,
    *,
    targets: Optional[list[str]] = None,
    tags: Optional[list[str]] = None,
) -> ProxmoxGuestNetworkImportResult:
    """Import guest subnets from registered Proxmox guest configurations."""

    profile_name = validate_network_name(profile_name, "Network profile name")
    # Check local state before contacting any node. Reopen it when merging.
    initial = find_network_profile(profile_name, workspace)
    proxmox_hosts = _load_selected_proxmox_hosts(
        workspace,
        targets=targets,
        tags=tags,
    )

    imported_networks: list[str] = []
    imported_subnets: list[NetworkSubnet] = []
    skipped_guests: list[str] = []
    scanned_guests = 0
    discovered: list[NetworkSubnet] = []

    for proxmox_host in proxmox_hosts:
        try:
            guests = list_containers(proxmox_host)
        except _SCAN_ERRORS as exc:
            skipped_guests.append(f"{proxmox_host.name}: {_scan_error(exc)}")
            continue
        for guest in guests:
            try:
                config = get_container_config(proxmox_host, guest.vmid)
            except _SCAN_ERRORS as exc:
                skipped_guests.append(f"{proxmox_host.name}/{guest.vmid}: {_scan_error(exc)}")
                continue
            scanned_guests += 1
            discovered.extend(_guest_subnets_from_config(proxmox_host, guest, config))

    if not scanned_guests and skipped_guests:
        return ProxmoxGuestNetworkImportResult(
            initial or NetworkProfile(profile_name), [], [], 0, skipped_guests,
        )
    with edit_network_profile(profile_name, workspace, create=True) as profile:
        existing_networks = {validate_network_cidr(value) for value in profile.guest_networks}
        for subnet in discovered:
            if subnet.cidr not in existing_networks:
                profile.guest_networks.append(subnet.cidr)
                existing_networks.add(subnet.cidr)
                imported_networks.append(subnet.cidr)
            if _add_subnet_if_missing(profile, subnet):
                imported_subnets.append(profile.subnets[-1])
    return ProxmoxGuestNetworkImportResult(
        profile=profile,
        imported_networks=imported_networks,
        imported_subnets=imported_subnets,
        scanned_guests=scanned_guests,
        skipped_guests=skipped_guests,
    )


def _load_selected_proxmox_hosts(
    workspace: Optional[str],
    *,
    targets: Optional[list[str]],
    tags: Optional[list[str]],
) -> list[ProxmoxHost]:
    registered_hosts = load_proxmox_hosts(workspace)
    if not registered_hosts:
        raise ValueError("No Proxmox hosts are registered; run 'proxmox add' first")
    proxmox_hosts = _filter_proxmox_hosts(
        registered_hosts,
        targets=targets,
        tags=tags,
    )
    if not proxmox_hosts:
        raise ValueError("No registered Proxmox hosts matched the import filters")
    return proxmox_hosts


def _filter_proxmox_hosts(
    hosts: list[ProxmoxHost],
    *,
    targets: Optional[list[str]],
    tags: Optional[list[str]],
) -> list[ProxmoxHost]:
    selected: set[int] = set()
    for target in targets or []:
        name = target.strip().lower()
        matches = [
            index for index, host in enumerate(hosts)
            if host.name.lower() == name or host.address.lower().rstrip(".") == name.rstrip(".")
        ]
        if len(matches) != 1:
            raise ValueError(f"Expected one registered Proxmox host for '{target}'")
        selected.add(matches[0])
    tag_set = set(tags or [])
    return [
        host for index, host in enumerate(hosts)
        if (not selected or index in selected) and tag_set.issubset(host.tags)
    ]


def _network_host_from_proxmox(host: ProxmoxHost) -> NetworkHost:
    roles = ["control-plane", "proxmox"]
    return NetworkHost(
        name=host.name,
        address=host.address,
        provider="proxmox",
        roles=roles,
        profile_ref=f"proxmox:{host.name}",
    )


def _upsert_proxmox_network_host(
    profile: NetworkProfile,
    incoming: NetworkHost,
) -> bool:
    address = validate_network_ip(incoming.address, "host address")
    match = None
    for index, existing in enumerate(profile.hosts):
        if existing.profile_ref == incoming.profile_ref or existing.name.lower() == incoming.name.lower():
            if match is not None or existing.provider != "proxmox":
                return False
            match = index
        elif validate_network_ip(existing.address) == address:
            return False
    if match is None:
        profile.hosts.append(incoming)
    else:
        profile.hosts[match] = incoming
    return True


def _guest_subnets_from_config(
    host: ProxmoxHost,
    guest: ContainerInfo,
    config: dict[str, str],
) -> list[NetworkSubnet]:
    subnets: list[NetworkSubnet] = []
    for key, value in config.items():
        interface_key = re.fullmatch(r"(net|ipconfig)([0-9]+)", key)
        if not interface_key:
            continue
        match = _CONFIG_IP_RE.search(value)
        if not match:
            continue
        raw_ip = match.group(1).strip()
        if not raw_ip or raw_ip.lower() in {"dhcp", "manual", "auto"}:
            continue
        try:
            interface = ipaddress.ip_interface(raw_ip)
        except ValueError:
            continue
        if interface.version != 4:
            continue
        # QEMU stores the address in ipconfigN and the VLAN on netN.
        # LXC keeps both fields in the same netN record.
        nic = config.get("net" + interface_key[2], "")
        vlan_id = _vlan_id_from_config(nic if interface_key[1] == "ipconfig" and nic else value)
        cidr = str(interface.network)
        subnets.append(
            NetworkSubnet(
                name=_subnet_name(host.name, guest.vmid, cidr),
                cidr=cidr,
                zone="guests",
                vlan_id=vlan_id,
            )
        )
    return subnets


def _vlan_id_from_config(value: str) -> Optional[int]:
    match = _CONFIG_VLAN_RE.search(value)
    if not match:
        return None
    return validate_network_vlan_id(match.group(1))


def _subnet_name(host_name: str, vmid: int, cidr: str) -> str:
    safe_cidr = (
        cidr.replace(".", "-")
        .replace("/", "-")
        .replace(":", "-")
    )
    return f"proxmox-{host_name}-{int(vmid)}-{safe_cidr}"[:64]


def _add_subnet_if_missing(profile: NetworkProfile, incoming: NetworkSubnet) -> bool:
    for existing in profile.subnets:
        if validate_network_cidr(existing.cidr) != incoming.cidr:
            continue
        if (
            existing.zone != incoming.zone
            or existing.vlan_id != incoming.vlan_id
            or existing.gateway != incoming.gateway
        ):
            raise ValueError(
                "Conflicting subnet definitions for "
                f"{incoming.cidr}: existing zone={existing.zone!r} "
                f"vlan_id={existing.vlan_id!r} gateway={existing.gateway!r}, "
                f"incoming zone={incoming.zone!r} vlan_id={incoming.vlan_id!r} "
                f"gateway={incoming.gateway!r}"
            )
        return False
    existing_names = {subnet.name.lower() for subnet in profile.subnets}
    name = incoming.name
    suffix = 2
    while name.lower() in existing_names:
        suffix_text = f"-{suffix}"
        name = incoming.name[: 64 - len(suffix_text)] + suffix_text
        suffix += 1
    if name != incoming.name:
        incoming = NetworkSubnet(
            name=name,
            cidr=incoming.cidr,
            zone=incoming.zone,
            vlan_id=incoming.vlan_id,
            gateway=incoming.gateway,
        )
    profile.subnets.append(incoming)
    return True


__all__ = [
    "ProxmoxGuestNetworkImportResult",
    "ProxmoxImportResult",
    "import_proxmox_guest_networks",
    "import_registered_proxmox_hosts",
]

"""Suggest candidate addresses from the Proxmox node's network inventory."""

from __future__ import annotations

import ipaddress
import shlex
import subprocess

from lib.proxmox import guest as proxmox_guest
from lib.proxmox.hosts import ProxmoxHost
from lib.validation import validate_network_interface_name
from lib.validators import validate_ip_address


def _read_lines(host: ProxmoxHost, opts: list[str], command: str) -> list[str]:
    result = proxmox_guest._ssh_run(host.address, host.user, opts, command, quiet=True)
    if result.returncode:
        raise proxmox_guest.ProvisionError("Could not read Proxmox address inventory")
    return result.stdout.splitlines()


def suggest_free_ips(
    host: ProxmoxHost,
    *,
    bridge: str | None = None,
    count: int = 5,
) -> list[str]:
    """Return candidate IPv4 addresses, or no suggestions on incomplete reads.

    A neighbour table cannot establish availability. DHCP reservations and
    devices without recent traffic may be invisible to the node.
    """
    if count <= 0:
        return []
    preferred = bridge or host.default_bridge or (host.facts.default_bridge if host.facts else None)
    try:
        if preferred:
            validate_network_interface_name(preferred)
        opts = proxmox_guest._ssh_opts(host.ssh_key)
        bridges = proxmox_guest._list_proxmox_bridges(host.address, host.user, opts)
        if not bridges:
            return []
        routes = proxmox_guest._get_default_routes(host.address, host.user, opts)
        selected = preferred or (routes[0][0] if routes else bridges[0])
        if selected not in bridges:
            return []
        validate_network_interface_name(selected)

        reserved = {host.address, *(gateway for _, gateway in routes if gateway)}
        network = None
        for line in _read_lines(host, opts, "ip -o -4 addr show"):
            fields = line.split()
            if len(fields) < 4 or fields[2] != "inet" or "/" not in fields[3]:
                return []
            address = ipaddress.IPv4Interface(fields[3])
            reserved.add(str(address.ip))
            if network is None and fields[1].split("@", 1)[0] == selected:
                network = address.network
        if network is None:
            return []

        # pmxcfs exposes every node's guest configs. grep returns 1 for a
        # successful scan without matches, and 2 for an incomplete scan.
        assignments = _read_lines(
            host, opts,
            r"grep -rhoE 'ip=[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+' "
            r'/etc/pve/nodes/*/qemu-server/ /etc/pve/nodes/*/lxc/ || test "$?" -eq 1',
        )
        for line in assignments:
            ip = line.removeprefix("ip=")
            if not validate_ip_address(ip):
                return []
            reserved.add(ip)
        for line in _read_lines(host, opts, f"ip -4 neigh show dev {shlex.quote(selected)}"):
            ip = line.partition(" ")[0]
            if not validate_ip_address(ip):
                return []
            reserved.add(ip)
    except (OSError, ValueError, subprocess.SubprocessError, proxmox_guest.ProvisionError):
        return []

    suggestions: list[str] = []
    for addr in network.hosts():
        ip_str = str(addr)
        if ip_str not in reserved:
            suggestions.append(ip_str)
            if len(suggestions) >= count:
                break
    return suggestions


__all__ = ["suggest_free_ips"]

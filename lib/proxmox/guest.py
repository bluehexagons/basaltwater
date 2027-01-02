#!/usr/bin/env python3
"""Shared Proxmox guest-provisioning helpers."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
import hashlib
import ipaddress
import json
import os
import re
import shlex
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from typing import Any, Callable, Optional

from lib.atomic_io import parse_json
from lib.command_results import command_error
from lib.concurrency import ResourceBusyError, resource_lock
from lib.proxmox.hosts import ProxmoxHost, ProxmoxHostFacts, ProxmoxStoragePool
from lib.ssh_enrollment import pin_verified_ed25519_key, public_key_fingerprint, require_replaceable_pins
from lib.ssh_utils import (
    build_ssh_command,
    ensure_remote_sudo,
    get_ssh_control_path,
    get_workspace_known_hosts_path,
    ssh_batch_mode,
    ssh_process_timeout,
)
from lib.types import StrList
from lib.validation import validate_filesystem_path, validate_network_interface_name
from lib.validators import validate_host, validate_ip_address, validate_username
from lib.vm_storage import storage_disk_serials


class ProvisionError(Exception):
    """Raised when guest provisioning fails."""


class GuestAlreadyExists(Exception):
    """An existing guest was identified by its Proxmox ID."""

    def __init__(self, message: str = "", *, vmid: int | None = None) -> None:
        super().__init__(message)
        self.vmid = vmid


@contextmanager
def guest_provisioning_locks(
    node: str,
    target_ip: str,
    hostname: str,
) -> Iterator[None]:
    """Reserve guest identity on this controller while allowing other guests."""
    resources = sorted(
        {
            f"{node}|address|{target_ip}",
            f"{node}|hostname|{hostname.lower()}",
        }
    )
    try:
        with ExitStack() as stack:
            for resource in resources:
                stack.enter_context(resource_lock("proxmox-guest", resource))
            yield
    except ResourceBusyError as exc:
        raise ProvisionError(
            f"Another basaltwater process is already provisioning {hostname} "
            f"({target_ip}) on {node}"
        ) from exc


def _proxmox_ssh_command(
    node_ip: str,
    user: str,
    ssh_opts: StrList,
    command: str,
) -> list[str]:
    """Build one multiplexed SSH command for a Proxmox node."""
    hosted_key = None
    if "-i" in ssh_opts:
        key_index = ssh_opts.index("-i") + 1
        if key_index < len(ssh_opts):
            hosted_key = ssh_opts[key_index]
    return [
        "ssh",
        *ssh_opts,
        "-o",
        "ControlMaster=auto",
        "-o",
        "ControlPersist=60s",
        "-o",
        f"ControlPath={get_ssh_control_path(node_ip, user, hosted_key)}",
        f"{user}@{node_ip}",
        command,
    ]


@contextmanager
def remote_proxmox_locks(
    node_ip: str,
    user: str,
    ssh_opts: StrList,
    resources: list[str],
    *,
    wait: bool,
    description: str,
) -> Iterator[None]:
    """Hold node-side flock leases for the lifetime of an SSH stdin stream."""
    lock_commands = ["set -eu", "install -d -m 0700 /run/lock/basaltwater"]
    for index, resource in enumerate(sorted(set(resources))):
        descriptor = 9 - index
        if descriptor < 3:
            raise ValueError("Too many Proxmox locks requested")
        digest = hashlib.sha256(resource.encode("utf-8")).hexdigest()
        lock_path = f"/run/lock/basaltwater/provision-{digest}.lock"
        lock_commands.append(f"exec {descriptor}>{shlex.quote(lock_path)}")
        flock_options = "--exclusive" if wait else "--exclusive --nonblock"
        lock_commands.append(
            f"flock {flock_options} {descriptor} || "
            f"{{ echo {shlex.quote('basaltwater lock busy: ' + description)} >&2; exit 75; }}"
        )
    lock_commands.extend(
        ["printf 'basaltwater-lock-ready\\n'", "cat >/dev/null"]
    )
    remote_command = shlex.join(
        ["/bin/sh", "-c", "; ".join(lock_commands)]
    )
    process = subprocess.Popen(
        _proxmox_ssh_command(node_ip, user, ssh_opts, remote_command),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert process.stdout is not None
        ready = process.stdout.readline()
        if ready != "basaltwater-lock-ready\n":
            _stdout, stderr = process.communicate()
            detail = stderr.strip() or f"SSH exited {process.returncode}"
            raise ProvisionError(
                f"Could not acquire Proxmox lock for {description} on "
                f"{node_ip}: {detail}"
            )
        yield
    finally:
        if process.stdin is not None:
            process.stdin.close()
            process.stdin = None
        try:
            process.communicate(timeout=30)
        except subprocess.TimeoutExpired:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


def _create_with_vmid_retry(
    create_guest: Callable[..., None],
    get_next_vmid: Callable[[], int],
    create_kwargs: dict[str, Any],
    *,
    attempts: int = 8,
) -> int:
    """Create a guest, retrying IDs that another provision claimed first."""
    for attempt in range(attempts):
        vmid = int(create_kwargs["vmid"])
        try:
            create_guest(**create_kwargs)
            return vmid
        except ProvisionError as exc:
            message = str(exc).lower()
            creation_failed = message.startswith((
                f"qm create {vmid} failed:",
                f"container creation failed for vmid {vmid}:",
            ))
            if (
                not creation_failed or "already exists" not in message
                or attempt + 1 == attempts
            ):
                raise
            print(
                f"  ⚠ VMID {vmid} was allocated concurrently; "
                "retrying with a new VMID"
            )
            create_kwargs["vmid"] = get_next_vmid()
    raise AssertionError("unreachable VMID retry state")


def _ssh_opts(hosted_key: Optional[str] = None) -> StrList:
    """Build SSH options list for Proxmox node connections."""
    opts = [
        "-o", f"UserKnownHostsFile={get_workspace_known_hosts_path()}",
        "-o", "StrictHostKeyChecking=yes",
        "-o", f"BatchMode={'yes' if ssh_batch_mode() else 'no'}",
        "-o", "ConnectTimeout=30",
        "-o", "ServerAliveInterval=30",
    ]
    if hosted_key:
        opts.extend(["-i", hosted_key])
    return opts


def _ssh_run(
    node_ip: str,
    user: str,
    ssh_opts: StrList,
    cmd: str,
    dry_run: bool = False,
    log_cmd: Optional[str] = None,
    quiet: bool = False,
    input_data: Optional[str] = None,
    timeout: int = 120,
    warn_on_failure: bool = True,
) -> subprocess.CompletedProcess[str]:
    """Run a command on the Proxmox host via SSH."""
    display_cmd = log_cmd if log_cmd is not None else cmd
    display_cmd = display_cmd[:80] + "..." if len(display_cmd) > 80 else display_cmd
    if not quiet:
        print(f"  Running on {node_ip}: {display_cmd}")
        sys.stdout.flush()

    if dry_run:
        print("  [DRY-RUN] Command not executed")
        return subprocess.CompletedProcess(
            args=[cmd], returncode=0, stdout="", stderr=""
        )

    ssh_cmd = _proxmox_ssh_command(node_ip, user, ssh_opts, cmd)
    result = subprocess.run(
        ssh_cmd,
        input=input_data,
        capture_output=True,
        text=True,
        timeout=ssh_process_timeout(timeout, batch_mode=ssh_batch_mode()),
    )
    if result.returncode != 0 and warn_on_failure:
        stderr = result.stderr.strip()
        if stderr and not quiet:
            print(f"    Warning: {stderr[:200]}")
        if not quiet:
            sys.stdout.flush()
    return result


def require_amd64_guest_host(
    node_ip: str,
    user: str,
    ssh_opts: StrList,
    *,
    ssh_run: Callable[..., subprocess.CompletedProcess[str]],
) -> None:
    """Check the target's native package architecture before creating a guest."""
    command = "dpkg --print-architecture"
    failure = f"Could not determine the architecture of Proxmox host {node_ip} with {command}"
    try:
        result = ssh_run(node_ip, user, ssh_opts, command)
    except (OSError, subprocess.SubprocessError) as exc:
        raise ProvisionError(failure) from exc
    architecture = (result.stdout or "").strip()
    if result.returncode or not re.fullmatch(r"[a-z0-9-]{1,32}", architecture):
        raise ProvisionError(failure)
    if architecture != "amd64":
        raise ProvisionError(
            f"Basaltwater guest provisioning requires an amd64 Proxmox host. "
            f"{node_ip} reports {architecture}. Choose an amd64 node or create the "
            "guest in Proxmox and run Basaltwater setup against its address."
        )


_STORAGE_CONTENT_CACHE: ContextVar[
    dict[tuple[str, str, str], subprocess.CompletedProcess[str]] | None
] = ContextVar("_STORAGE_CONTENT_CACHE", default=None)


@contextmanager
def proxmox_storage_content_cache() -> Iterator[None]:
    """Cache read-only ``pvesm status --content`` lookups within one provision."""
    if _STORAGE_CONTENT_CACHE.get() is not None:
        yield
        return
    token = _STORAGE_CONTENT_CACHE.set({})
    try:
        yield
    finally:
        _STORAGE_CONTENT_CACHE.reset(token)


def _query_storage_content_status(
    node_ip: str,
    user: str,
    ssh_opts: StrList,
    content_filter: str,
    *,
    dry_run: bool = False,
) -> subprocess.CompletedProcess[str]:
    cache = None if dry_run else _STORAGE_CONTENT_CACHE.get()
    key = (node_ip, user, content_filter)
    if cache is not None and key in cache:
        return cache[key]
    result = _ssh_run(
        node_ip,
        user,
        ssh_opts,
        f"pvesm status --content {shlex.quote(content_filter)}",
        dry_run=dry_run,
    )
    if cache is not None and result.returncode == 0:
        cache[key] = result
    return result


def _storage_pool_supports_content(
    pool: str,
    content_filter: str,
    node_ip: str,
    user: str,
    ssh_opts: StrList,
    dry_run: bool = False,
    *,
    strict: bool = False,
) -> bool:
    result = _query_storage_content_status(
        node_ip,
        user,
        ssh_opts,
        content_filter,
        dry_run=dry_run,
    )

    if dry_run:
        return True

    if result.returncode != 0:
        if strict:
            return False
        fallback_result = _ssh_run(
            node_ip, user, ssh_opts,
            "pvesm status",
            dry_run=dry_run,
        )
        if fallback_result.returncode != 0:
            return False

        for line in fallback_result.stdout.strip().split('\n')[1:]:
            parts = line.split()
            if parts and parts[0] == pool and len(parts) >= 3 and parts[2] == "active":
                return True
        return False

    for line in result.stdout.strip().split('\n')[1:]:
        parts = line.split()
        if parts and parts[0] == pool and len(parts) >= 3 and parts[2] == "active":
            return True

    return False


def _parse_bridge_list(stdout: str) -> StrList:
    bridges = [bridge.strip() for bridge in stdout.splitlines() if bridge.strip()]
    if "vmbr0" in bridges:
        bridges = ["vmbr0"] + [bridge for bridge in bridges if bridge != "vmbr0"]
    return bridges


def _list_proxmox_bridges(
    node_ip: str,
    user: str,
    ssh_opts: StrList,
    dry_run: bool = False,
) -> StrList:
    """Return available Linux bridge interfaces on the Proxmox host."""
    result = _ssh_run(
        node_ip,
        user,
        ssh_opts,
        "ip -o link show type bridge | awk -F': ' '{print $2}' | cut -d@ -f1 | sort -u",
        dry_run=dry_run,
    )

    if dry_run:
        return ["vmbr0"]

    if result.returncode != 0:
        stderr = (result.stderr or "").strip()
        raise ProvisionError(
            f"Failed to query bridges on Proxmox host {node_ip}: "
            f"{stderr or 'ssh command failed'}"
        )

    return _parse_bridge_list(result.stdout)


def auto_detect_bridge(
    node_ip: str,
    user: str = "root",
    hosted_key: Optional[str] = None,
    dry_run: bool = False,
    preferred_bridge: Optional[str] = None,
) -> str:
    """Auto-detect the guest bridge, preferring the host's default route."""
    opts = _ssh_opts(hosted_key)
    bridges = _list_proxmox_bridges(node_ip, user, opts, dry_run=dry_run)

    if not bridges:
        raise ProvisionError(
            "No Linux network bridge found on the Proxmox host"
        )

    if preferred_bridge:
        if preferred_bridge not in bridges:
            raise ProvisionError(
                f"Configured bridge '{preferred_bridge}' was not found on the Proxmox host"
            )
        bridge = preferred_bridge
    else:
        routes = _get_default_routes(node_ip, user, opts, dry_run=dry_run)
        bridge = routes[0][0] if routes else bridges[0]
        if bridge not in bridges:
            raise ProvisionError(
                f"Default route uses '{bridge}', which is not a Proxmox bridge; "
                "specify --bridge explicitly"
            )
    print(f"  ✓ Detected bridge: {bridge}")
    return bridge


def _get_node_name(
    node_ip: str,
    user: str,
    ssh_opts: StrList,
    dry_run: bool = False,
) -> Optional[str]:
    """Return the short hostname for the Proxmox node."""
    result = _ssh_run(
        node_ip,
        user,
        ssh_opts,
        "hostname -s",
        dry_run=dry_run,
    )
    if dry_run:
        return "pve"
    if result.returncode != 0:
        return None
    node_name = (result.stdout or "").strip()
    return node_name or None


def _get_corosync_config(
    node_ip: str,
    user: str,
    ssh_opts: StrList,
    dry_run: bool = False,
) -> str:
    """Return the cluster corosync config when available."""
    result = _ssh_run(
        node_ip,
        user,
        ssh_opts,
        "cat /etc/pve/corosync.conf",
        dry_run=dry_run,
    )
    if dry_run:
        return (
            "totem {\n"
            "  cluster_name: homelab\n"
            "}\n"
            "nodelist {\n"
            "  node {\n"
            "    name: pve1\n"
            "    ring0_addr: 10.0.0.10\n"
            "  }\n"
            "  node {\n"
            "    name: pve2\n"
            "    ring0_addr: 10.0.0.11\n"
            "  }\n"
            "}\n"
        )
    if result.returncode != 0:
        return ""
    return result.stdout or ""


def _parse_corosync_config(config_text: str) -> tuple[Optional[str], list[tuple[str, str]]]:
    """Extract cluster name and member node addresses from corosync config text."""
    cluster_match = re.search(r"cluster_name:\s*(\S+)", config_text)
    cluster_name = cluster_match.group(1) if cluster_match else None

    nodes: list[tuple[str, str]] = []
    for block in re.findall(r"node\s*\{(.*?)\}", config_text, flags=re.DOTALL):
        name_match = re.search(r"name:\s*(\S+)", block)
        address_match = re.search(r"ring0_addr:\s*(\S+)", block)
        if not name_match or not address_match:
            continue
        nodes.append((name_match.group(1), address_match.group(1)))
    return cluster_name, nodes


def _get_bridge_prefix_length(
    node_ip: str,
    user: str,
    ssh_opts: StrList,
    bridge: str,
    dry_run: bool = False,
) -> str:
    result = _ssh_run(
        node_ip, user, ssh_opts,
        f"ip -o -f inet addr show dev {shlex.quote(bridge)} | awk 'NR==1 {{print $4}}'",
        dry_run=dry_run,
    )

    if dry_run:
        return "24"

    cidr = result.stdout.strip()
    if not cidr or "/" not in cidr:
        raise ProvisionError(f"Could not detect IPv4 prefix length for bridge {bridge}")

    prefix = cidr.split("/", 1)[1]
    print(f"  ✓ Detected bridge network: {cidr}")
    return prefix


def _parse_default_routes(stdout: str) -> list[tuple[str, str | None]]:
    try:
        rows = parse_json(stdout)
        if not isinstance(rows, list):
            raise ValueError("Expected route list")
        routes = []
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("dev"), str):
                raise ValueError("Missing route device")
            device = validate_network_interface_name(row["dev"])
            gateway = row.get("gateway")
            if gateway is not None and not validate_ip_address(gateway):
                raise ValueError("Invalid gateway")
            routes.append((device, gateway))
        return routes
    except ValueError as exc:
        raise ProvisionError("Invalid IPv4 default route data from Proxmox host") from exc


def _get_default_routes(
    node_ip: str,
    user: str,
    ssh_opts: StrList,
    dry_run: bool = False,
) -> list[tuple[str, str | None]]:
    """Keep each IPv4 default route's device and optional gateway together."""
    if dry_run:
        return [("vmbr0", "10.0.0.1")]
    result = _ssh_run(node_ip, user, ssh_opts, "ip -j -4 route show default")
    if result.returncode:
        raise ProvisionError("Could not query IPv4 default routes on Proxmox host")
    return _parse_default_routes(result.stdout)


def _get_guest_gateway(
    node_ip: str,
    user: str,
    ssh_opts: StrList,
    bridge: str,
    guest_interface: ipaddress.IPv4Interface,
    dry_run: bool = False,
) -> str:
    """Resolve the guest gateway from the selected bridge and guest subnet."""
    if dry_run:
        result = subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")
    else:
        result = _ssh_run(
            node_ip,
            user,
            ssh_opts,
            (
                "ip -4 route show default && "
                f"ip -o -4 addr show dev {shlex.quote(bridge)}"
            ),
            dry_run=False,
        )
        if result.returncode != 0:
            raise ProvisionError(
                f"Could not inspect IPv4 routing for Proxmox bridge {bridge}"
            )

    network = guest_interface.network
    guest_ip = guest_interface.ip
    bridge_addresses: list[ipaddress.IPv4Address] = []
    for line in (result.stdout or "").splitlines():
        route_match = re.search(r"^default\s+via\s+(\S+)\s+dev\s+(\S+)", line)
        if route_match and route_match.group(2) == bridge:
            try:
                route_gateway = ipaddress.IPv4Address(route_match.group(1))
            except ipaddress.AddressValueError:
                continue
            if route_gateway in network and route_gateway != guest_ip:
                print(f"  ✓ Detected gateway on {bridge}: {route_gateway}")
                return str(route_gateway)

        address_match = re.search(r"\sinet\s+(\d+\.\d+\.\d+\.\d+)/\d+", line)
        if address_match:
            try:
                bridge_addresses.append(ipaddress.IPv4Address(address_match.group(1)))
            except ipaddress.AddressValueError:
                continue

    for bridge_address in bridge_addresses:
        if bridge_address in network and bridge_address != guest_ip:
            print(f"  ✓ Using {bridge} address as guest gateway: {bridge_address}")
            return str(bridge_address)

    for candidate in network.hosts():
        if candidate == guest_ip:
            continue
        print(
            f"  ⚠ No gateway route or bridge address found in {network}; "
            f"assuming {candidate}"
        )
        return str(candidate)

    raise ProvisionError(
        f"Could not infer a gateway for {guest_interface}; specify --gateway"
    )


def _is_usable_nameserver(addr: str) -> bool:
    """Return True for a non-local unicast nameserver address."""
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return False
    if ip.is_loopback or ip.is_link_local or ip.is_unspecified or ip.is_multicast:
        return False
    return True


def _parse_host_nameservers(
    stdout: str,
    *,
    fallback_gateway: Optional[str] = None,
) -> StrList:
    seen: set[str] = set()
    nameservers: StrList = []
    for ns in (stdout or "").split('\n'):
        ns = ns.strip()
        if not ns or ns in seen:
            continue
        if not _is_usable_nameserver(ns):
            continue
        seen.add(ns)
        nameservers.append(ns)
        if len(nameservers) >= 3:
            break

    if not nameservers:
        if fallback_gateway and _is_usable_nameserver(fallback_gateway):
            print(
                "  ⚠ No usable upstream DNS detected on the Proxmox node; "
                f"using gateway {fallback_gateway}"
            )
            return [fallback_gateway]
        print("  ⚠ No usable nameservers detected on host; using 1.1.1.1")
        return ["1.1.1.1"]

    print(f"  ✓ Detected nameservers: {', '.join(nameservers)}")
    return nameservers


def _get_host_nameservers(
    node_ip: str,
    user: str,
    ssh_opts: StrList,
    dry_run: bool = False,
    *,
    bridge: Optional[str] = None,
    fallback_gateway: Optional[str] = None,
) -> StrList:
    """Get upstream DNS from the Proxmox node, preferring the selected bridge."""
    commands: StrList = []
    if bridge:
        commands.append(
            f"resolvectl dns {shlex.quote(bridge)} 2>/dev/null | "
            "awk '{for (i=2;i<=NF;i++) print $i}'"
        )
    commands.extend(
        [
            "resolvectl dns 2>/dev/null | awk '{for (i=2;i<=NF;i++) print $i}'",
            "grep -oP '^nameserver\\s+\\K\\S+' /etc/resolv.conf",
        ]
    )
    result = _ssh_run(
        node_ip, user, ssh_opts,
        "; ".join(commands),
        dry_run=dry_run,
    )

    if dry_run:
        return [fallback_gateway or "1.1.1.1"]

    return _parse_host_nameservers(result.stdout or "", fallback_gateway=fallback_gateway)


def _get_next_vmid(
    node_ip: str,
    user: str,
    ssh_opts: StrList,
    dry_run: bool = False,
) -> int:
    """Get the next available VMID from the Proxmox cluster."""
    result = _ssh_run(
        node_ip, user, ssh_opts,
        "pvesh get /cluster/nextid",
        dry_run=dry_run,
    )

    if dry_run:
        return 100

    raw = (result.stdout or "").strip()
    if result.returncode or not re.fullmatch(r"[1-9][0-9]{2,8}", raw):
        raise ProvisionError(f"Could not determine next VMID: {command_error(result, 'invalid ID')}")
    vmid = int(raw)

    print(f"  ✓ Next VMID: {vmid}")
    return vmid


def _resolve_storage_pool(
    pool_arg: str,
    node_ip: str,
    user: str,
    ssh_opts: StrList,
    content_filter: str,
    dry_run: bool = False,
    *,
    strict_content: bool = False,
) -> str:
    """Resolve a storage pool name."""
    if pool_arg != "auto":
        if not _storage_pool_supports_content(
            pool_arg,
            content_filter,
            node_ip,
            user,
            ssh_opts,
            dry_run=dry_run,
            strict=strict_content,
        ):
            raise ProvisionError(
                f"Storage pool '{pool_arg}' does not support content type '{content_filter}'"
            )
        print(f"  ✓ Using storage pool: {pool_arg} ({content_filter})")
        return pool_arg

    result = _query_storage_content_status(
        node_ip,
        user,
        ssh_opts,
        content_filter,
        dry_run=dry_run,
    )

    if dry_run:
        print("  [DRY-RUN] Would resolve storage pool")
        return (
            "local"
            if content_filter in {"import", "iso", "snippets"}
            else "local-lvm"
        )

    if result.returncode != 0:
        raise ProvisionError(
            f"Could not query storage pools for content type '{content_filter}'"
        )

    for line in result.stdout.strip().split('\n')[1:]:
        parts = line.split()
        if len(parts) >= 3 and parts[2] == "active":
            pool = parts[0]
            print(f"  ✓ Auto-selected storage pool: {pool}")
            return pool

    raise ProvisionError(
        "No suitable storage pool found. Specify one explicitly with --storage root POOL AMOUNT or --storage template POOL"
    )


def _parse_storage_pools(stdout: str) -> list[ProxmoxStoragePool]:
    storage_pools: list[ProxmoxStoragePool] = []
    for line in stdout.splitlines()[1:]:
        parts = line.split()
        if len(parts) < 3:
            continue
        storage_pools.append(
            ProxmoxStoragePool(
                name=parts[0],
                type=parts[1],
                status=parts[2],
            )
        )
    return storage_pools


def _parse_active_storage_names(stdout: str) -> set[str]:
    pools: set[str] = set()
    for line in stdout.splitlines()[1:]:
        parts = line.split()
        if len(parts) < 3:
            continue
        if parts[2] == "active":
            pools.add(parts[0])
    return pools


def _list_storage_pools(
    node_ip: str,
    user: str,
    ssh_opts: StrList,
    dry_run: bool = False,
) -> list[ProxmoxStoragePool]:
    """Return storage pools reported by ``pvesm status``."""
    result = _ssh_run(
        node_ip,
        user,
        ssh_opts,
        "pvesm status",
        dry_run=dry_run,
    )
    if dry_run:
        return [
            ProxmoxStoragePool(
                name="local",
                type="dir",
                status="active",
                content=["iso", "backup", "vztmpl"],
            ),
            ProxmoxStoragePool(
                name="local-lvm",
                type="lvmthin",
                status="active",
                content=["images", "rootdir"],
            ),
        ]
    if result.returncode != 0:
        stderr = (result.stderr or "").strip()
        raise ProvisionError(
            f"Could not query storage pools on {node_ip}: "
            f"{stderr or 'ssh command failed'}"
        )

    return _parse_storage_pools(result.stdout)


def _list_storage_names_for_content(
    node_ip: str,
    user: str,
    ssh_opts: StrList,
    content_type: str,
    dry_run: bool = False,
) -> set[str]:
    """Return pools supporting a specific content type."""
    result = _ssh_run(
        node_ip,
        user,
        ssh_opts,
        f"pvesm status --content {shlex.quote(content_type)}",
        dry_run=dry_run,
    )
    if dry_run:
        defaults = {
            "images": {"local-lvm"},
            "rootdir": {"local-lvm"},
            "vztmpl": {"local"},
        }
        return set(defaults.get(content_type, set()))
    if result.returncode != 0:
        return set()

    return _parse_active_storage_names(result.stdout)


def _choose_storage_pool(
    storage_pools: list[ProxmoxStoragePool],
    *,
    required_content: tuple[str, ...],
    preferred_names: tuple[str, ...],
) -> Optional[str]:
    """Pick a preferred active pool supporting at least one required content type."""
    active_pools = [
        pool for pool in storage_pools
        if (pool.status or "").lower() == "active"
    ]
    candidates = [
        pool for pool in active_pools
        if any(content in pool.content for content in required_content)
    ]
    if not candidates:
        return None

    for preferred in preferred_names:
        if not preferred:
            continue
        for pool in candidates:
            if pool.name == preferred:
                return pool.name
    return candidates[0].name


_PROBE_PROXMOX_HOST_SCRIPT = r"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import subprocess

COMMANDS = {
    "bridges": ["sh", "-c", "ip -o link show type bridge | awk -F': ' '{print $2}' | cut -d@ -f1 | sort -u"],
    "storage": ["pvesm", "status"],
    "images": ["pvesm", "status", "--content", "images"],
    "rootdir": ["pvesm", "status", "--content", "rootdir"],
    "vztmpl": ["pvesm", "status", "--content", "vztmpl"],
    "node_name": ["hostname", "-s"],
    "routes": ["ip", "-j", "-4", "route", "show", "default"],
    "nameservers": ["sh", "-c", "resolvectl dns 2>/dev/null | awk '{for (i=2;i<=NF;i++) print $i}'; grep -oP '^nameserver\\s+\\K\\S+' /etc/resolv.conf"],
}


def _run(item: tuple[str, list[str]]) -> tuple[str, dict[str, object]]:
    key, cmd = item
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    return key, {"rc": proc.returncode, "stdout": proc.stdout or "", "stderr": proc.stderr or ""}


with ThreadPoolExecutor(max_workers=4) as executor:
    payload = dict(executor.map(_run, COMMANDS.items()))
print(json.dumps(payload))
"""


def probe_proxmox_host(
    node_ip: str,
    user: str = "root",
    hosted_key: Optional[str] = None,
    dry_run: bool = False,
) -> ProxmoxHostFacts:
    """Probe a Proxmox node for bridges, gateway, nameservers, and storage defaults."""
    ssh_opts = _ssh_opts(hosted_key)
    if dry_run:
        storage_pools = _list_storage_pools(node_ip, user, ssh_opts, dry_run=True)
        return ProxmoxHostFacts(
            node_name="pve",
            bridges=["vmbr0"],
            gateway="10.0.0.1",
            nameservers=["1.1.1.1"],
            storage_pools=storage_pools,
            default_root_storage="local-lvm",
            default_template_storage="local",
            default_bridge="vmbr0",
        )

    result = _ssh_run(
        node_ip,
        user,
        ssh_opts,
        "python3 -",
        dry_run=False,
        log_cmd="Probe Proxmox host bridges, routes, DNS, and storage pools",
        input_data=_PROBE_PROXMOX_HOST_SCRIPT,
    )
    if result.returncode != 0:
        raise ProvisionError(
            f"Could not probe Proxmox host {node_ip}: {command_error(result, 'ssh command failed')}"
        )
    try:
        probe = json.loads(result.stdout or "")
    except json.JSONDecodeError as exc:
        raise ProvisionError(f"Proxmox host {node_ip} returned invalid probe data") from exc
    if not isinstance(probe, dict):
        raise ProvisionError(f"Proxmox host {node_ip} returned invalid probe data")

    def section(name: str) -> tuple[int, str, str]:
        entry = probe.get(name)
        if not isinstance(entry, dict):
            raise ProvisionError(f"Proxmox host {node_ip} probe omitted '{name}'")
        rc = entry.get("rc")
        stdout = entry.get("stdout", "")
        stderr = entry.get("stderr", "")
        if type(rc) is not int or not isinstance(stdout, str) or not isinstance(stderr, str):
            raise ProvisionError(f"Proxmox host {node_ip} returned malformed '{name}' probe data")
        return rc, stdout, stderr

    bridges_rc, bridges_out, bridges_err = section("bridges")
    if bridges_rc != 0:
        raise ProvisionError(
            f"Failed to query bridges on Proxmox host {node_ip}: "
            f"{bridges_err.strip() or 'ssh command failed'}"
        )
    bridges = _parse_bridge_list(bridges_out)

    storage_rc, storage_out, storage_err = section("storage")
    if storage_rc != 0:
        raise ProvisionError(
            f"Could not query storage pools on {node_ip}: "
            f"{storage_err.strip() or 'ssh command failed'}"
        )
    storage_pools = _parse_storage_pools(storage_out)

    content_pools: dict[str, set[str]] = {}
    for content_type in ("images", "rootdir", "vztmpl"):
        rc, stdout, _stderr = section(content_type)
        content_pools[content_type] = _parse_active_storage_names(stdout) if rc == 0 else set()
    for pool in storage_pools:
        pool.content = [
            content_type
            for content_type in ("images", "rootdir", "vztmpl")
            if pool.name in content_pools[content_type]
        ]

    default_root_storage = _choose_storage_pool(
        storage_pools,
        required_content=("images", "rootdir"),
        preferred_names=("local-lvm", "local"),
    )
    default_template_storage = _choose_storage_pool(
        storage_pools,
        required_content=("vztmpl",),
        preferred_names=("local", default_root_storage or ""),
    )

    node_rc, node_out, _node_err = section("node_name")
    node_name = (node_out.strip() or None) if node_rc == 0 else None

    routes_rc, routes_out, _routes_err = section("routes")
    if routes_rc != 0:
        raise ProvisionError("Could not query IPv4 default routes on Proxmox host")
    routes = _parse_default_routes(routes_out)
    # A saved default overrides automatic bridge selection during setup.
    # Leave it unset when the host routes through a non-bridge interface.
    device, gateway = routes[0] if routes else (None, None)

    _ns_rc, ns_out, _ns_err = section("nameservers")
    return ProxmoxHostFacts(
        node_name=node_name,
        bridges=bridges,
        gateway=gateway,
        nameservers=_parse_host_nameservers(ns_out),
        storage_pools=storage_pools,
        default_root_storage=default_root_storage,
        default_template_storage=default_template_storage,
        default_bridge=device if device in bridges else None,
    )


def probe_proxmox_cluster(
    seed_address: str,
    user: str = "root",
    hosted_key: Optional[str] = None,
    *,
    tags: Optional[StrList] = None,
    dry_run: bool = False,
) -> list[ProxmoxHost]:
    """Probe every node in a Proxmox cluster from a single reachable seed node."""
    ssh_opts = _ssh_opts(hosted_key)
    _cluster_name, members = _parse_corosync_config(
        _get_corosync_config(seed_address, user, ssh_opts, dry_run=dry_run)
    )
    if not members:
        seed_name = _get_node_name(seed_address, user, ssh_opts, dry_run=dry_run)
        members = [(seed_name or seed_address, seed_address)]

    discovered_hosts: list[ProxmoxHost] = []
    seen_names: set[str] = set()
    seen_addresses: set[str] = set()
    for configured_name, address in members:
        facts = probe_proxmox_host(
            address,
            user=user,
            hosted_key=hosted_key,
            dry_run=dry_run,
        )
        host_name = facts.node_name or configured_name or address
        address_key = address.lower().rstrip(".")
        if host_name.lower() in seen_names or address_key in seen_addresses:
            raise ProvisionError("Cluster discovery returned a duplicate Proxmox node name or address")
        seen_names.add(host_name.lower())
        seen_addresses.add(address_key)
        discovered_hosts.append(
            ProxmoxHost(
                name=host_name,
                address=address,
                user=user,
                ssh_key=hosted_key,
                default_storage=facts.default_root_storage,
                default_template_storage=facts.default_template_storage,
                default_bridge=facts.default_bridge,
                facts=facts,
                tags=list(tags or []),
            )
        )
    return discovered_hosts


def _build_guest_hostname(
    target_ip: str,
    friendly_name: Optional[str],
    *,
    default_prefix: str = "guest",
) -> str:
    """Derive a hostname for any Proxmox guest."""
    if friendly_name:
        hostname = re.sub(r'[^a-z0-9-]', '-', friendly_name.lower()).strip('-')
        hostname = re.sub(r'-+', '-', hostname)
        if hostname:
            return hostname[:63].rstrip('-') or hostname[:63]

    return (f"{default_prefix}-{target_ip.replace('.', '-')}")[:63]


def read_guest_public_key(path: str, *, setup_user: str | None = None) -> str:
    """Report and stage the same bounded public identity for initial guest logins."""
    if setup_user and not validate_username(setup_user):
        raise ProvisionError("Invalid guest login username")
    try:
        validate_filesystem_path(path, must_exist=True)
        with open(path, encoding="utf-8") as source:
            key = source.read(16385)
        if len(key) > 16384:
            raise ValueError("SSH public key exceeds 16 KiB")
        key = key.strip()
        fingerprint = public_key_fingerprint(key)
    except (OSError, RuntimeError, ValueError) as exc:
        raise ProvisionError(f"Guest provisioning requires one valid OpenSSH public key in the .pub file: {exc}") from exc
    accounts = "root" if not setup_user or setup_user == "root" else f"root and {setup_user}"
    print(f"  Guest SSH access for {accounts}: {fingerprint}")
    return key


def _resolve_public_key_path(ssh_key: Optional[str]) -> Optional[str]:
    """Return a readable public key matching a readable private key, if any."""
    if not ssh_key:
        return None
    expanded_key = os.path.abspath(os.path.expanduser(ssh_key))
    pub_path = expanded_key + ".pub"
    try:
        if (
            os.path.isfile(expanded_key)
            and os.access(expanded_key, os.R_OK)
            and os.path.getsize(expanded_key) > 0
            and os.path.isfile(pub_path)
            and os.access(pub_path, os.R_OK)
            and os.path.getsize(pub_path) > 0
        ):
            return pub_path
    except OSError:
        return None
    return None


def _public_identity(private_path: str) -> list[bytes]:
    """Compare key type and blob only, so a copied comment cannot mask reuse."""
    public_path = private_path + ".pub"
    if not os.path.isfile(public_path):
        return []
    with open(public_path, "rb") as source:
        return source.read(16385).split(maxsplit=2)[:2]


def resolve_guest_ssh_key(
    *, home: Optional[str] = None, node_key: Optional[str] = None,
) -> Optional[str]:
    """Find a conventional guest identity without implicitly selecting a node key."""
    ssh_dir = os.path.join(os.path.expanduser(home or "~"), ".ssh")
    node = os.path.expanduser(node_key) if node_key else None
    for identity_name in ("id_ed25519", "id_ecdsa", "id_rsa"):
        candidate = os.path.join(ssh_dir, identity_name)
        try:
            if not os.path.isfile(candidate) or not os.access(candidate, os.R_OK):
                continue
            if node and (os.path.realpath(candidate) == os.path.realpath(node)
                         or os.path.exists(node) and os.path.samefile(candidate, node)
                         or _public_identity(node) == _public_identity(candidate)):
                continue
        except OSError:
            continue
        if _resolve_public_key_path(candidate):
            return candidate
    return None


def ensure_guest_ipv4_route(
    target_interface: str,
    gateway: str,
    username: str,
    ssh_key: Optional[str],
    *,
    dry_run: bool = False,
) -> None:
    """Verify and repair a provisioned guest's live IPv4 default route.

    Proxmox stores the initial gateway in guest metadata, but cloud-init or a
    later network backend can still bring up the address without installing
    the corresponding route.  This runs after guest SSH is available and
    before package setup, so a hosted guest can recover without an operator
    logging in manually.  Persistent configuration is written by the regular
    static-network setup step later in the run.
    """
    if not validate_username(username):
        raise ProvisionError(f"Invalid guest SSH username: {username}")

    try:
        parsed_interface = ipaddress.ip_interface(target_interface)
        parsed_gateway = ipaddress.ip_address(gateway)
    except ValueError as exc:
        raise ProvisionError(
            f"Invalid guest IPv4 route settings: {target_interface}, {gateway}"
        ) from exc
    if not isinstance(parsed_interface, ipaddress.IPv4Interface):
        raise ProvisionError("Provisioned guest route requires an IPv4 interface")
    if not isinstance(parsed_gateway, ipaddress.IPv4Address):
        raise ProvisionError("Provisioned guest route requires an IPv4 gateway")
    if parsed_gateway not in parsed_interface.network:
        raise ProvisionError(
            f"Guest gateway {parsed_gateway} is not reachable on {parsed_interface.network}"
        )

    if dry_run:
        print(
            "  [DRY-RUN] Would verify and repair the guest IPv4 default route "
            f"via {parsed_gateway}"
        )
        return

    target_ip = str(parsed_interface.ip)
    gateway_ip = str(parsed_gateway)
    control_path = get_ssh_control_path(target_ip, username, ssh_key)
    if not ensure_remote_sudo(
        target_ip,
        username,
        ssh_key,
        control_path=control_path,
    ):
        raise ProvisionError(
            f"Remote sudo authentication was not available for {username}@{target_ip}"
        )
    route_replace = (
        'ip -4 route replace default via "$gateway" dev "$interface"'
        if username == "root"
        else 'sudo -n ip -4 route replace default via "$gateway" dev "$interface"'
    )
    remote_script = "\n".join(
        [
            "set -eu",
            f"target_ip={shlex.quote(target_ip)}",
            f"gateway={shlex.quote(gateway_ip)}",
            "interface=$(ip -o -4 addr show | awk -v target=\"$target_ip\" '$4 ~ (\"^\" target \"/\") {print $2; exit}')",
            'if [ -z "$interface" ]; then',
            '  echo "Could not find the guest interface carrying $target_ip" >&2',
            "  exit 1",
            "fi",
            'expected="$gateway $interface"',
            'current=$(ip -4 route show default | awk \'$1 == "default" {print $3 " " $5; exit}\')',
            'if [ "$current" = "$expected" ]; then',
            '  echo already',
            "  exit 0",
            "fi",
            route_replace,
            'current=$(ip -4 route show default | awk \'$1 == "default" {print $3 " " $5; exit}\')',
            'if [ "$current" != "$expected" ]; then',
            '  echo "Guest default route did not become $expected" >&2',
            "  exit 1",
            "fi",
            "echo repaired",
        ]
    )
    batch_mode = ssh_batch_mode()
    command = build_ssh_command(
        target_ip,
        username,
        ssh_key,
        remote_command=remote_script,
        batch_mode=batch_mode,
        connect_timeout=30,
        server_alive_interval=30,
        control_path=control_path,
    )
    result = subprocess.run(
        command,
        capture_output=True,
        text=True,
        timeout=ssh_process_timeout(60, batch_mode=batch_mode),
    )
    if result.returncode != 0:
        detail = command_error(result, "unknown SSH error")
        raise ProvisionError(
            f"Could not verify or repair the guest IPv4 route as {username}: {detail}"
        )

    if "repaired" in (result.stdout or ""):
        print(f"  ✓ Repaired guest IPv4 default route via {gateway_ip}")
    else:
        print(f"  ✓ Guest IPv4 default route already uses {gateway_ip}")


def require_cacheable_guest_disks(
    host: str, username: str, ssh_key: Optional[str], names: StrList,
) -> None:
    """Refuse a cache for a guest data disk that has no LVM volume to attach it to."""

    if not validate_username(username) or not validate_host(host):
        raise ProvisionError("Invalid guest SSH endpoint")
    batch_mode = ssh_batch_mode()
    result = subprocess.run(
        build_ssh_command(
            host, username, ssh_key,
            remote_command="lsblk --json --nodeps --output SERIAL,FSTYPE",
            batch_mode=batch_mode,
            control_path=get_ssh_control_path(host, username, ssh_key),
        ),
        capture_output=True, text=True, check=False,
        timeout=ssh_process_timeout(60, batch_mode=batch_mode),
    )
    if result.returncode != 0:
        raise ProvisionError(
            f"Could not inspect data disks on {host}: {command_error(result, 'SSH failed')}"
        )
    try:
        devices = parse_json(result.stdout)["blockdevices"]
        formats = {device["serial"]: device["fstype"] for device in devices if device.get("serial")}
    except (ValueError, TypeError, KeyError, AttributeError) as exc:
        raise ProvisionError(f"Could not read the data disks reported by {host}") from exc
    for name in names:
        observed = [formats[serial] for serial in storage_disk_serials(name) if serial in formats]
        if not observed:
            raise ProvisionError(f"Data disk {name} is not visible on {host}")
        if observed != ["LVM2_member"]:
            raise ProvisionError(
                f"Data disk {name} was set up as a plain partition, which cannot take a cache. "
                "Add a new data disk with its own cache in one command, then copy the data to it"
            )


def _guest_ssh_reachable_from_controller(target_ip: str, *, count_refusal: bool = False) -> bool:
    """Probe TCP readiness when guest policy excludes node-originated SSH.

    This does not authenticate the guest; the subsequent SSH connection must
    still verify its enrolled host key. A TCP refusal is evidence of an
    occupied address for allocation checks, but never of SSH readiness.
    """
    if not validate_ip_address(target_ip):
        raise ProvisionError("Invalid guest IPv4 address")
    try:
        with socket.create_connection((target_ip, 22), timeout=3):
            return True
    except ConnectionRefusedError:
        return count_refusal
    except OSError:
        return False


def _wait_for_guest_ssh(
    target_ip: str,
    node_ip: str,
    user: str,
    ssh_opts: StrList,
    timeout: int = 90,
    dry_run: bool = False,
    *,
    label: str = "Guest",
) -> None:
    """Wait for sshd inside a newly provisioned guest to accept TCP connections."""
    if dry_run:
        return

    guest_label = label.lower()
    print(
        f"  Waiting for {guest_label} SSH at {target_ip}:22 "
        "(cloud-init may still be completing)..."
    )
    deadline = time.monotonic() + timeout
    attempts = 0
    progress_interval = max(1, 30 // 3)
    probe = (
        f"timeout 3 bash -c '</dev/tcp/{shlex.quote(target_ip)}/22' "
        f"&& echo READY"
    )
    last_err = ""
    retry_delays = (1, 1, 2)
    while time.monotonic() < deadline:
        attempts += 1
        result = _ssh_run(
            node_ip,
            user,
            ssh_opts,
            probe,
            dry_run=False,
            quiet=True,
        )
        if (
            result.returncode == 0 and "READY" in result.stdout
        ) or _guest_ssh_reachable_from_controller(target_ip):
            print(f"  ✓ {label} SSH is reachable at {target_ip}:22")
            sys.stdout.flush()
            return
        last_err = (result.stderr or result.stdout or "").strip()
        if attempts % progress_interval == 0:
            elapsed = min(timeout, int(timeout - max(0, deadline - time.monotonic())))
            print(
                f"  Still waiting for {guest_label} SSH "
                f"({elapsed}s elapsed; cloud-init may still be completing)..."
            )
        sleep_seconds = retry_delays[attempts - 1] if attempts <= len(retry_delays) else 3
        time.sleep(sleep_seconds)
    raise ProvisionError(
        f"Timed out after {timeout}s waiting for {guest_label} SSH on {target_ip}:22 "
        f"(last probe: {last_err or 'no response'})"
    )


def find_guests_mentioning(
    node_ip: str, user: str, ssh_opts: StrList, tool: str, values: StrList, *,
    ssh_run: Callable[..., subprocess.CompletedProcess[str]], dry_run: bool = False,
) -> list[int]:
    """Return VMIDs whose stored ``qm`` or ``pct`` configuration contains any value.

    This includes partial, pending and snapshot matches, so callers still read
    each result. Reading every guest instead takes about a second for each one.
    """
    directory, label = {"qm": ("/etc/pve/qemu-server", "VMs"), "pct": ("/etc/pve/lxc", "containers")}[tool]
    patterns = " ".join(f"-e {shlex.quote(value)}" for value in values if value)
    if not patterns:
        raise ValueError("A guest lookup needs an address or name")
    result = ssh_run(node_ip, user, ssh_opts, f"cd {directory} || exit 2; grep -rliF {patterns} .", dry_run=dry_run)
    if dry_run or result.returncode == 1:  # grep found nothing
        return []
    if result.returncode != 0:
        raise ProvisionError(f"Failed to query {label} on {node_ip}: {command_error(result)}")
    names = (re.fullmatch(r"\./([0-9]+)\.conf", line) for line in (result.stdout or "").splitlines())
    return sorted(int(name[1]) for name in names if name)


def _guest_known_hosts_paths() -> StrList:
    return [get_workspace_known_hosts_path(), "~/.ssh/known_hosts"]


# Run in one SSH request. Stopped guests cannot answer probes. Include pending
# assignments of both guest types across the cluster, but skip old snapshots.
_CHECK_GUEST_ADDRESS = r"""
from __future__ import annotations

import errno
import re
import socket
import subprocess
import sys
import threading
from pathlib import Path

nodes, address = sys.argv[1:]
assigned = re.compile(r"(?:^|[,\s])ip=" + re.escape(address) + r"(?=/|,|\s|$)")
members = list(Path(nodes).iterdir())
if not members:
    sys.exit(1)
for node in members:
    for kind in ("qemu-server", "lxc"):
        for path in (node / kind).iterdir():
            if path.suffix != ".conf":
                continue
            active = True
            for line in path.read_text().splitlines():
                if line.startswith("["):
                    active = line.strip() == "[PENDING]"
                elif active and re.match(r"(?:ipconfig|net)[0-9]+:", line) and assigned.search(line):
                    print("ASSIGNED")
                    sys.exit(0)

tcp_state = {"status": "NO_REPLY", "error": None}


def _probe_tcp() -> None:
    try:
        with socket.create_connection((address, 22), timeout=3):
            tcp_state["status"] = "IN_USE"
    except ConnectionRefusedError:
        tcp_state["status"] = "IN_USE"
    except TimeoutError:
        tcp_state["status"] = "NO_REPLY"
    except OSError as exc:
        if exc.errno != errno.EHOSTUNREACH:
            tcp_state["error"] = exc
        else:
            tcp_state["status"] = "NO_REPLY"


tcp_thread = threading.Thread(target=_probe_tcp, daemon=True)
tcp_thread.start()
ping = subprocess.run(["ping", "-c", "1", "-W", "2", address], stdout=subprocess.DEVNULL)
if ping.returncode == 0:
    print("IN_USE")
elif ping.returncode == 1:
    tcp_thread.join()
    if tcp_state["error"] is not None:
        raise tcp_state["error"]
    print(tcp_state["status"])
else:
    sys.exit(1)
"""


def require_unused_guest_address(target_ip: str, node_ip: str, user: str, ssh_opts: StrList) -> None:
    """Require a successful inventory check and no response at a new guest's address.

    Together with creating the guest and reading its keys through Proxmox, this
    is what lets a new guest replace SSH host keys saved for a retired machine.
    """
    if not validate_ip_address(target_ip):
        raise ProvisionError("Invalid guest IPv4 address")
    with ThreadPoolExecutor(max_workers=1) as executor:
        controller_probe = executor.submit(
            _guest_ssh_reachable_from_controller,
            target_ip,
            count_refusal=True,
        )
        result = _ssh_run(
            node_ip, user, ssh_opts,
            shlex.join(["python3", "-", "/etc/pve/nodes", target_ip]),
            input_data=_CHECK_GUEST_ADDRESS, quiet=True,
        )
        status = (result.stdout or "").strip()
        if result.returncode or status not in {"ASSIGNED", "IN_USE", "NO_REPLY"}:
            raise ProvisionError(f"Could not check whether guest address {target_ip} is unused")
        if status == "ASSIGNED":
            raise ProvisionError(f"Guest address {target_ip} is already assigned in Proxmox")
        controller_answered = False if status == "IN_USE" else controller_probe.result()
    if status == "IN_USE" or controller_answered:
        raise ProvisionError(
            f"A machine already answers at {target_ip}, but no guest on {node_ip} is configured with "
            "that address. Choose a free address, or shut that machine down first"
        )
    try:
        require_replaceable_pins(target_ip, _guest_known_hosts_paths())
    except (OSError, RuntimeError, ValueError) as exc:
        raise ProvisionError(f"Could not prepare SSH host trust for {target_ip}: {exc}") from exc


def enroll_provisioned_guest_host_keys(
    target_ip: str,
    node_ip: str,
    user: str,
    ssh_opts: StrList,
    *,
    tool: str,
    vmid: int | None,
    dry_run: bool = False,
    new_guest: bool,
) -> None:
    """Read the selected guest's host keys and pin its Ed25519 key.

    Saved keys that differ belong to an earlier machine when this run created
    the guest. For any other guest, an operator has to accept the change.
    """
    if dry_run:
        print(f"  [DRY-RUN] Would verify the guest SSH host key for {target_ip}")
        return
    if (tool not in {"qm", "pct"} or type(vmid) is not int
            or not 100 <= vmid <= 999999999 or not validate_ip_address(target_ip)):
        raise ProvisionError(f"Missing or invalid Proxmox guest identity for {target_ip}")

    read_keys = [
        "/bin/sh", "-c",
        'set -eu; /bin/cat /etc/ssh/ssh_host_ed25519_key.pub; '
        'for key in /etc/ssh/ssh_host_ecdsa_key.pub /etc/ssh/ssh_host_rsa_key.pub; do '
        'if [ -f "$key" ]; then printf "\\n"; /bin/cat "$key"; fi; done',
    ]
    command = (
        ["qm", "guest", "exec", str(vmid), "--timeout", "15", "--synchronous", "1", "--"]
        if tool == "qm" else ["pct", "exec", str(vmid), "--"]
    )

    def replace_retired(detail: str) -> bool:
        print(f"  Replacing SSH host keys saved for an earlier machine at {target_ip}:")
        for line in detail.splitlines():
            print(f"    {line}")
        return True

    def confirm_replacement(detail: str) -> bool:
        print(detail)
        print(f"Verify the fingerprint for {tool} {vmid} on Proxmox node {node_ip}.")
        print("At the guest console, run ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub")
        try:
            return input("Accept this SSH host key and continue setup? [y/N] ").strip().lower() in {"y", "yes"}
        except (EOFError, KeyboardInterrupt):
            print()
            return False

    try:
        result = _ssh_run(node_ip, user, ssh_opts, shlex.join(command + read_keys), quiet=True)
        if result.returncode != 0:
            raise RuntimeError("Proxmox guest command failed")
        public_keys = result.stdout or ""
        if tool == "qm":
            status = parse_json(public_keys)
            if (not isinstance(status, dict) or status.get("exited") != 1
                    or status.get("exitcode") != 0 or status.get("out-truncated")
                    or not isinstance(status.get("out-data"), str)):
                raise RuntimeError("QEMU guest agent returned no complete, successful key read")
            public_keys = status["out-data"]
        key_lines = [line for line in public_keys.splitlines() if line.strip()]
        if not key_lines or len(key_lines) > 3:
            raise RuntimeError("guest returned an unexpected SSH public key list")
        ed25519_key, *alternate_keys = key_lines
        known_hosts_paths = pin_verified_ed25519_key(
            target_ip, ed25519_key, _guest_known_hosts_paths(),
            additional_public_keys=alternate_keys,
            confirm_replacement=(
                replace_retired if new_guest else None if ssh_batch_mode() else confirm_replacement
            ),
        )
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        raise ProvisionError(
            f"Could not verify the guest SSH host key for {target_ip} via {tool} {vmid}: {exc}"
        ) from exc
    print("  ✓ Verified guest SSH host key in " + ", ".join(known_hosts_paths))


def refresh_managed_guest_host_keys(
    target_ip: str,
    node_ip: str,
    user: str,
    hosted_key: Optional[str],
    *,
    tool: str,
    vmid: int | None,
    dry_run: bool = False,
) -> None:
    """Refresh a saved guest's host key through its authenticated Proxmox node.

    The caller is responsible for matching the guest and node against saved
    provisioning metadata before using this helper. Unsaved or adopted guests
    must continue through explicit operator-confirmed host-key enrollment.
    """
    enroll_provisioned_guest_host_keys(
        target_ip, node_ip, user, _ssh_opts(hosted_key),
        tool=tool, vmid=vmid, dry_run=dry_run, new_guest=False,
    )


__all__ = [
    "ProvisionError",
    "_build_guest_hostname",
    "_get_bridge_prefix_length",
    "_get_corosync_config",
    "_get_guest_gateway",
    "_get_default_routes",
    "_get_host_nameservers",
    "_get_next_vmid",
    "_get_node_name",
    "_is_usable_nameserver",
    "_parse_corosync_config",
    "_list_proxmox_bridges",
    "_list_storage_names_for_content",
    "_list_storage_pools",
    "_query_storage_content_status",
    "_resolve_public_key_path",
    "proxmox_storage_content_cache",
    "read_guest_public_key",
    "resolve_guest_ssh_key",
    "_resolve_storage_pool",
    "_ssh_opts",
    "_ssh_run",
    "_storage_pool_supports_content",
    "ensure_guest_ipv4_route",
    "enroll_provisioned_guest_host_keys",
    "find_guests_mentioning",
    "refresh_managed_guest_host_keys",
    "require_amd64_guest_host",
    "require_unused_guest_address",
    "_wait_for_guest_ssh",
    "auto_detect_bridge",
    "probe_proxmox_cluster",
    "probe_proxmox_host",
]

#!/usr/bin/env python3
"""Workspace registry of known Proxmox hosts.

Each host record persists the connection details needed to manage Proxmox
guests on it (IP/hostname, SSH user, optional SSH key, optional default
storage pool, optional friendly description). Records are stored in
``proxmox_hosts.json`` inside the active workspace.
"""

from __future__ import annotations

import os
from dataclasses import asdict, dataclass, field, replace
from typing import Optional, cast

from lib.atomic_io import DEFAULT_JSON_MAX_BYTES, read_json_file, write_json_atomic
from lib.state_read import StateReadError
from lib.concurrency import resource_lock
from lib.types import JSONDict, JSONList
from lib.validation import validate_filesystem_path
from lib.validators import validate_host, validate_username
from lib.workspace import ensure_workspace_dir, normalize_workspace_dir


PROXMOX_HOSTS_FILENAME = "proxmox_hosts.json"
PROXMOX_HOST_SCHEMA_VERSION = 1
PROXMOX_PROVIDER = "proxmox"


def _optional_string(data: JSONDict, key: str) -> Optional[str]:
    value = data.get(key)
    if value is not None and not isinstance(value, str):
        raise ValueError(f"Proxmox field '{key}' must be a string")
    return value


def _string_list(data: JSONDict, key: str) -> list[str]:
    value = data.get(key)
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ValueError(f"Proxmox field '{key}' must be a list of strings")
    return value


@dataclass
class ProxmoxStoragePool:
    """Cached metadata for a storage pool discovered on a Proxmox node."""

    name: str
    type: Optional[str] = None
    status: Optional[str] = None
    content: list[str] = field(default_factory=list)

    def to_dict(self) -> JSONDict:
        return cast(JSONDict, asdict(self))

    @classmethod
    def from_dict(cls, data: JSONDict) -> "ProxmoxStoragePool":
        if not isinstance(data.get("name"), str) or not data["name"]:
            raise ValueError("Proxmox storage pool record missing 'name'")
        return cls(
            name=data["name"],
            type=_optional_string(data, "type"),
            status=_optional_string(data, "status"),
            content=_string_list(data, "content"),
        )


@dataclass
class ProxmoxHostFacts:
    """Cached discovery data for a Proxmox node."""

    node_name: Optional[str] = None
    bridges: list[str] = field(default_factory=list)
    gateway: Optional[str] = None
    nameservers: list[str] = field(default_factory=list)
    storage_pools: list[ProxmoxStoragePool] = field(default_factory=list)
    default_root_storage: Optional[str] = None
    default_template_storage: Optional[str] = None
    default_bridge: Optional[str] = None

    def to_dict(self) -> JSONDict:
        payload = {
            "node_name": self.node_name,
            "bridges": list(self.bridges),
            "gateway": self.gateway,
            "nameservers": list(self.nameservers),
            "storage_pools": [pool.to_dict() for pool in self.storage_pools],
            "default_root_storage": self.default_root_storage,
            "default_template_storage": self.default_template_storage,
            "default_bridge": self.default_bridge,
        }
        return cast(JSONDict, payload)

    @classmethod
    def from_dict(cls, data: JSONDict) -> "ProxmoxHostFacts":
        storage_raw = data.get("storage_pools")
        if storage_raw is None:
            storage_raw = []
        if not isinstance(storage_raw, list):
            raise ValueError("Proxmox host facts 'storage_pools' must be a list")
        storage_pools: list[ProxmoxStoragePool] = []
        for entry in storage_raw:
            if not isinstance(entry, dict):
                raise ValueError("Proxmox host facts storage pool entries must be objects")
            storage_pools.append(ProxmoxStoragePool.from_dict(cast(JSONDict, entry)))
        return cls(
            node_name=_optional_string(data, "node_name"),
            bridges=_string_list(data, "bridges"),
            gateway=_optional_string(data, "gateway"),
            nameservers=_string_list(data, "nameservers"),
            storage_pools=storage_pools,
            default_root_storage=_optional_string(data, "default_root_storage"),
            default_template_storage=_optional_string(data, "default_template_storage"),
            default_bridge=_optional_string(data, "default_bridge"),
        )


@dataclass
class ProxmoxHost:
    """Connection details and cached discovery data for a Proxmox node."""

    name: str
    address: str
    schema_version: int = PROXMOX_HOST_SCHEMA_VERSION
    provider: str = PROXMOX_PROVIDER
    user: str = "root"
    ssh_key: Optional[str] = None
    description: Optional[str] = None
    default_storage: Optional[str] = None
    default_template_storage: Optional[str] = None
    default_bridge: Optional[str] = None
    facts: Optional[ProxmoxHostFacts] = None
    tags: list[str] = field(default_factory=list)

    def to_dict(self) -> JSONDict:
        return cast(JSONDict, asdict(self))

    @classmethod
    def from_dict(cls, data: JSONDict) -> "ProxmoxHost":
        if type(data.get("schema_version")) is not int or data.get("schema_version") != PROXMOX_HOST_SCHEMA_VERSION:
            raise ValueError(
                "Unsupported Proxmox host record schema; remove and re-register "
                "this development record with 'basaltw proxmox add'"
            )
        if data.get("provider") != PROXMOX_PROVIDER:
            raise ValueError(
                "Proxmox host record must declare provider='proxmox'; remove and "
                "re-register this development record with 'basaltw proxmox add'"
            )
        if "name" not in data or "address" not in data:
            raise ValueError("Proxmox host record missing 'name' or 'address'")
        for key in ("name", "address", "user"):
            if key in data and not isinstance(data[key], str):
                raise ValueError(f"Proxmox host '{key}' must be a string")
        for key in ("ssh_key", "description", "default_storage", "default_template_storage", "default_bridge"):
            if data.get(key) is not None and not isinstance(data[key], str):
                raise ValueError(f"Proxmox host '{key}' must be a string")
        if data.get("facts") is not None and not isinstance(data["facts"], dict):
            raise ValueError("Proxmox host 'facts' must be an object")
        tags = _string_list(data, "tags")
        return cls(
            name=str(data["name"]),
            address=str(data["address"]),
            schema_version=PROXMOX_HOST_SCHEMA_VERSION,
            provider=PROXMOX_PROVIDER,
            user=str(data.get("user") or "root"),
            ssh_key=cast(Optional[str], data.get("ssh_key")),
            description=cast(Optional[str], data.get("description")),
            default_storage=cast(Optional[str], data.get("default_storage")),
            default_template_storage=cast(
                Optional[str], data.get("default_template_storage")
            ),
            default_bridge=cast(Optional[str], data.get("default_bridge")),
            facts=(
                ProxmoxHostFacts.from_dict(cast(JSONDict, data["facts"]))
                if isinstance(data.get("facts"), dict)
                else None
            ),
            tags=tags,
        )


def get_proxmox_hosts_path(workspace: Optional[str] = None) -> str:
    """Return the registry JSON path inside the workspace."""
    return os.path.join(normalize_workspace_dir(workspace), PROXMOX_HOSTS_FILENAME)


def _load_raw(path: str) -> JSONList:
    try:
        data = read_json_file(path)
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as exc:
        raise StateReadError(path, "unreadable, unsafe, or malformed Proxmox host registry") from exc
    if not isinstance(data, list):
        raise StateReadError(path, "Proxmox host registry must contain a JSON array")
    return cast(JSONList, data)


def _load_proxmox_hosts_unlocked(
    workspace: Optional[str] = None,
) -> list[ProxmoxHost]:
    path = get_proxmox_hosts_path(workspace)
    raw = _load_raw(path)
    hosts: list[ProxmoxHost] = []
    for index, entry in enumerate(raw):
        if not isinstance(entry, dict):
            raise StateReadError(path, "Proxmox host entries must be objects")
        try:
            host = ProxmoxHost.from_dict(cast(JSONDict, entry))
            _validate_host_record(host)
        except ValueError as exc:
            raise StateReadError(path, f"invalid Proxmox host record {index}") from exc
        hosts.append(host)
    return hosts


def load_proxmox_hosts(workspace: Optional[str] = None) -> list[ProxmoxHost]:
    """Load all registered Proxmox hosts."""
    path = get_proxmox_hosts_path(workspace)
    with resource_lock("proxmox-hosts", path, wait=True):
        return _load_proxmox_hosts_unlocked(workspace)


def _save_proxmox_hosts_unlocked(
    hosts: list[ProxmoxHost],
    workspace: Optional[str] = None,
) -> str:
    references: set[str] = set()
    for host in hosts:
        _validate_host_record(host)
        # The CLI accepts either field in the same argument. A host may use
        # its own address as its name, but cannot hide another host's address.
        keys = {host.name.strip().lower().rstrip("."), host.address.lower().rstrip(".")}
        if references.intersection(keys):
            raise ValueError("Proxmox host name or address matches multiple records")
        references.update(keys)
    ensure_workspace_dir(workspace)
    path = get_proxmox_hosts_path(workspace)
    payload = [host.to_dict() for host in hosts]
    write_json_atomic(path, payload, mode=0o600, sort_keys=True, max_bytes=DEFAULT_JSON_MAX_BYTES)
    return path


def save_proxmox_hosts(
    hosts: list[ProxmoxHost],
    workspace: Optional[str] = None,
) -> str:
    """Persist the registry, returning the file path."""
    path = get_proxmox_hosts_path(workspace)
    with resource_lock("proxmox-hosts", path, wait=True):
        _load_proxmox_hosts_unlocked(workspace)
        return _save_proxmox_hosts_unlocked(hosts, workspace)


def _matching_host_index(
    hosts: list[ProxmoxHost], name: str, address: str,
) -> int | None:
    name_lc = name.lower()
    address_lc = address.lower().rstrip(".")
    matches = [
        index for index, host in enumerate(hosts)
        if host.name.lower() == name_lc or host.address.lower().rstrip(".") == address_lc
    ]
    if len(matches) > 1:
        raise ValueError("Proxmox host name or address matches multiple existing records")
    return matches[0] if matches else None


def find_proxmox_host(
    name_or_address: str, workspace: Optional[str] = None
) -> Optional[ProxmoxHost]:
    """Find a unique host by name or address, including in older registries."""
    hosts = load_proxmox_hosts(workspace)
    needle = name_or_address.strip()
    index = _matching_host_index(hosts, needle, needle)
    return hosts[index] if index is not None else None


def _merge_host_tags(existing: list[str], incoming: list[str]) -> list[str]:
    tags = list(existing)
    for tag in incoming:
        if tag not in tags:
            tags.append(tag)
    return tags


def merge_proxmox_host(existing: ProxmoxHost, incoming: ProxmoxHost) -> ProxmoxHost:
    """Merge discovered host data into an existing registry entry."""
    return ProxmoxHost(
        name=incoming.name,
        address=incoming.address,
        schema_version=PROXMOX_HOST_SCHEMA_VERSION,
        provider=PROXMOX_PROVIDER,
        user=existing.user or incoming.user,
        ssh_key=existing.ssh_key or incoming.ssh_key,
        description=existing.description or incoming.description,
        default_storage=existing.default_storage or incoming.default_storage,
        default_template_storage=(
            existing.default_template_storage or incoming.default_template_storage
        ),
        default_bridge=existing.default_bridge or incoming.default_bridge,
        facts=incoming.facts or existing.facts,
        tags=_merge_host_tags(existing.tags, incoming.tags),
    )


def _validate_host_record(host: ProxmoxHost) -> None:
    if host.schema_version != PROXMOX_HOST_SCHEMA_VERSION:
        raise ValueError(
            f"Unsupported Proxmox host schema version: {host.schema_version}"
        )
    if host.provider != PROXMOX_PROVIDER:
        raise ValueError(
            f"Invalid provider for Proxmox host: {host.provider!r}"
        )
    if not host.name or not host.name.strip():
        raise ValueError("Proxmox host name is required")
    if any(ord(char) < 32 or ord(char) == 127 for char in host.name):
        raise ValueError("Proxmox host name must not contain control characters")
    if not host.address or not host.address.strip():
        raise ValueError("Proxmox host address is required")
    if not validate_host(host.address):
        raise ValueError(f"Invalid Proxmox host address: {host.address}")
    if not validate_username(host.user):
        raise ValueError(f"Invalid Proxmox SSH user: {host.user}")
    if host.ssh_key:
        validate_filesystem_path(host.ssh_key, must_exist=False)


def add_proxmox_host(
    host: ProxmoxHost,
    workspace: Optional[str] = None,
    *,
    replace: bool = False,
) -> ProxmoxHost:
    """Add or replace a host in the registry.

    Raises ValueError if the host already exists and ``replace`` is False.
    """
    _validate_host_record(host)

    path = get_proxmox_hosts_path(workspace)
    with resource_lock("proxmox-hosts", path, wait=True):
        hosts = _load_proxmox_hosts_unlocked(workspace)
        matching_index = _matching_host_index(hosts, host.name, host.address)
        if matching_index is not None:
            existing = hosts[matching_index]
            if not replace:
                if existing.name.lower() == host.name.lower():
                    raise ValueError(
                        f"Proxmox host '{host.name}' already exists; "
                        "use --replace to update"
                    )
                raise ValueError(
                    f"Proxmox host address '{host.address}' already exists as "
                    f"'{existing.name}'; use --replace to update"
                )
            hosts[matching_index] = host
        else:
            hosts.append(host)
        _save_proxmox_hosts_unlocked(hosts, workspace)
        return host


def sync_proxmox_host(
    host: ProxmoxHost,
    workspace: Optional[str] = None,
) -> ProxmoxHost:
    """Insert or merge a host by matching either name or address."""
    return sync_proxmox_hosts([host], workspace)[0]


def sync_proxmox_hosts(
    discovered: list[ProxmoxHost], workspace: Optional[str] = None,
) -> list[ProxmoxHost]:
    """Resolve a discovery batch against one registry snapshot and save it once."""
    if not discovered:
        return []
    path = get_proxmox_hosts_path(workspace)
    with resource_lock("proxmox-hosts", path, wait=True):
        hosts = _load_proxmox_hosts_unlocked(workspace)
        updated = hosts.copy()
        claimed: set[int] = set()
        saved = []
        for host in discovered:
            _validate_host_record(host)
            index = _matching_host_index(hosts, host.name, host.address)
            if index is None:
                updated.append(host)
                saved.append(host)
                continue
            if index in claimed:
                raise ValueError("Multiple discovered nodes match one registered Proxmox host")
            claimed.add(index)
            updated[index] = merge_proxmox_host(hosts[index], host)
            saved.append(updated[index])
        _save_proxmox_hosts_unlocked(updated, workspace)
        return saved


def update_proxmox_host_facts(
    expected: ProxmoxHost, facts: ProxmoxHostFacts, workspace: str | None = None,
) -> ProxmoxHost:
    """Cache a probe only if the registration is unchanged since the SSH read began."""
    path = get_proxmox_hosts_path(workspace)
    with resource_lock("proxmox-hosts", path, wait=True):
        hosts = _load_proxmox_hosts_unlocked(workspace)
        index = _matching_host_index(hosts, expected.name, expected.address)
        if index is None or hosts[index] != expected:
            raise ValueError("Proxmox registration changed during probe. Check the host and probe again.")
        updated = replace(
            expected,
            default_storage=expected.default_storage or facts.default_root_storage,
            default_template_storage=expected.default_template_storage or facts.default_template_storage,
            default_bridge=expected.default_bridge or facts.default_bridge,
            facts=facts,
        )
        hosts[index] = updated
        _save_proxmox_hosts_unlocked(hosts, workspace)
        return updated


def update_proxmox_host_ssh_identity(
    expected: ProxmoxHost,
    ssh_key: str | None,
    workspace: str | None = None,
) -> ProxmoxHost:
    """Save verified cluster SSH access without discarding concurrent registry edits."""
    path = get_proxmox_hosts_path(workspace)
    with resource_lock("proxmox-hosts", path, wait=True):
        hosts = _load_proxmox_hosts_unlocked(workspace)
        for index, current in enumerate(hosts):
            if (current.name.lower() != expected.name.lower()
                    or current.address.lower().rstrip(".") != expected.address.lower().rstrip(".")):
                continue
            if current.user != expected.user or current.ssh_key not in (expected.ssh_key, ssh_key):
                raise ValueError("Proxmox SSH registration changed during cluster join; inspect the saved connection")
            updated = replace(current, ssh_key=ssh_key, facts=None)
            _validate_host_record(updated)
            hosts[index] = updated
            _save_proxmox_hosts_unlocked(hosts, workspace)
            return updated
        raise ValueError("Proxmox registration was removed or renamed during cluster join; register the verified node again")


def remove_proxmox_host(
    name_or_address: str, workspace: Optional[str] = None
) -> bool:
    """Remove a host by name or address, including an incompatible record."""
    needle = name_or_address.strip()
    needle_lc = needle.lower()
    path = get_proxmox_hosts_path(workspace)
    with resource_lock("proxmox-hosts", path, wait=True):
        raw = _load_raw(path)
        retained: JSONList = []
        for entry in raw:
            if not isinstance(entry, dict):
                retained.append(entry)
                continue
            name = entry.get("name")
            address = entry.get("address")
            if (
                isinstance(name, str)
                and name.lower() == needle_lc
            ) or (
                isinstance(address, str)
                and address.lower().rstrip(".") == needle_lc.rstrip(".")
            ):
                continue
            retained.append(entry)
        if len(retained) == len(raw):
            return False
        if len(raw) - len(retained) > 1:
            raise ValueError("Proxmox host name or address matches multiple records")
        ensure_workspace_dir(workspace)
        write_json_atomic(path, retained, mode=0o600, sort_keys=True, max_bytes=DEFAULT_JSON_MAX_BYTES)
        return True

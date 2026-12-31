#!/usr/bin/env python3

from __future__ import annotations

import hashlib
import os
import re
import time
import uuid
from dataclasses import asdict, dataclass
from collections.abc import Callable, Iterator
from typing import Optional, Any

from lib.state_read import StateReadError, read_state_object
from lib.config import RetiredSetupConfigError, SetupConfig, _normalize_nested_specs
from lib.concurrency import resource_lock
from lib.atomic_io import DEFAULT_JSON_MAX_BYTES, remove_file_durable, write_json_atomic
from lib.builds.setup_state import BuildSetupRecoveryRequired, require_no_pending_build_setup
from lib.nginx_validation import validate_nginx_path
from lib.deploy_utils import parse_deploy_spec
from lib.validators import validate_host, validate_username
from lib.setup_rules.deployments import validate_deploy_specs
from lib.validation import (
    memory_string_kib,
    validate_filesystem_path,
    validate_network_interface_name,
    validate_network_ip,
    validate_no_control_characters,
    validate_proxmox_storage_name,
    validate_system_hostname,
    validate_vm_storage_name,
)
from lib.workspace import get_history_dir, get_setup_cache_dir
from lib.setup_directories import directory_fd


def _get_entrypoint_metadata(operation: str) -> dict[str, str]:
    """Return user-facing CLI metadata stored with workspace state."""

    return {
        "script": "basaltw",
        "command": f"basaltw {operation}",
    }


def _cache_filename(host: str) -> str:
    normalized_host = host.lower().rstrip('.')
    safe_host = re.sub(r'[^a-zA-Z0-9._-]', '_', normalized_host)
    host_hash = hashlib.sha256(normalized_host.encode()).hexdigest()[:8]
    return f"{safe_host}_{host_hash}.json"


def _cache_path_for_host(host: str, workspace: str | None = None) -> str:
    cache_dir = get_setup_cache_dir(workspace) if workspace is not None else get_setup_cache_dir()
    return os.path.join(cache_dir, _cache_filename(host))


def _write_cache_record(path: str, record: dict[str, Any]) -> None:
    write_json_atomic(path, record, mode=0o600, max_bytes=DEFAULT_JSON_MAX_BYTES)


def get_cache_path_for_host(host: str) -> str:
    cache_path = _cache_path_for_host(host)
    with directory_fd(os.path.dirname(cache_path), create=True, mode=0o700) as directory:
        if os.fstat(directory).st_uid != os.geteuid():
            raise ValueError("Setup cache directory must belong to this account")
        os.fchmod(directory, 0o700)
    return cache_path


def get_proxmox_setup_ssh_identity(
    host: str, workspace: str | None = None,
) -> tuple[str, str | None] | None:
    """Read a current Proxmox setup's transport identity without creating a cache."""
    if not validate_host(host):
        raise ValueError("Invalid Proxmox setup host")
    cache_path = _cache_path_for_host(host, workspace)
    data = _cache_record(cache_path)
    if data is None or data["system_type"] != "server_proxmox":
        return None
    if data["host"].lower().rstrip(".") != host.lower().rstrip("."):
        raise ValueError("Proxmox setup cache host mismatch")
    key = data["args"].get("ssh_key")
    if key is not None:
        if not isinstance(key, str):
            raise ValueError("Invalid cached Proxmox SSH identity")
        validate_filesystem_path(key)
    return cache_path, key


def update_proxmox_setup_ssh_identity(
    host: str, expected_key: str | None, ssh_key: str | None, workspace: str | None = None,
) -> None:
    """Update only SSH access after a join, preserving setup and history metadata."""
    if ssh_key is not None:
        validate_filesystem_path(ssh_key)
    cache_path = _cache_path_for_host(host, workspace)
    with resource_lock("setup-cache", cache_path, wait=True):
        identity = get_proxmox_setup_ssh_identity(host, workspace)
        if identity is None or identity[1] not in (expected_key, ssh_key):
            raise ValueError("Proxmox setup SSH identity changed during cluster join; inspect the saved setup")
        data = _cache_record(cache_path)
        if data is None:
            raise ValueError("Proxmox setup cache disappeared during cluster join")
        data["args"]["ssh_key"] = ssh_key
        _write_cache_record(cache_path, data)


def _get_history_path_for_run(host: str, operation: str, end_time: float) -> str:
    """Return a unique history filename for a completed setup or patch run."""

    history_dir = get_history_dir()
    os.makedirs(history_dir, mode=0o700, exist_ok=True)

    identity = _cache_filename(host).removesuffix(".json")
    timestamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(end_time))
    run_id = uuid.uuid4().hex[:12]
    return os.path.join(
        history_dir,
        f"{timestamp}_{operation}_{identity}_{run_id}.json",
    )


@dataclass(frozen=True)
class SuccessfulSetup:
    config: SetupConfig
    operation: str
    end_time: float

    @property
    def description(self) -> str:
        stamp = time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(self.end_time))
        return f"last successful {self.operation} on {stamp}"


def last_successful_setup(host: str) -> SuccessfulSetup | None:
    """Read completed controller runs independently of mutable retry state."""
    directory = get_history_dir()
    identity = re.escape(_cache_filename(host).removesuffix(".json"))
    pattern = re.compile(rf"\d{{8}}T\d{{6}}Z_(?:setup|patch)_{identity}_[0-9a-f]{{12}}\.json")
    try:
        with os.scandir(directory) as entries:
            names = sorted((entry.name for entry in entries if pattern.fullmatch(entry.name)), reverse=True)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise StateReadError(directory, "unreadable setup history directory") from exc

    # Names sort by UTC second. Within that second compare actual end times,
    # since neither the operation nor the random suffix indicates run order.
    latest: SuccessfulSetup | None = None
    for name in names:
        stamp, operation = name.split("_", 2)[:2]
        if latest and stamp != time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(latest.end_time)):
            break
        path = os.path.join(directory, name)
        data = read_state_object(path)
        if data is None:
            raise StateReadError(path, "setup history disappeared during lookup")
        validate_setup_cache_structure(path, data)
        end = data.get("end_time")
        if type(end) not in (int, float):
            raise StateReadError(path, "invalid setup history end time")
        try:
            recorded_stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(end))
        except (ValueError, OSError, OverflowError) as exc:
            raise StateReadError(path, "invalid setup history end time") from exc
        if (data["host"].lower().rstrip(".") != host.lower().rstrip(".")
                or data.get("operation") != operation or type(data.get("success")) is not bool
                or recorded_stamp != stamp):
            raise StateReadError(path, "invalid setup history metadata")
        if data["success"] and (latest is None or end > latest.end_time):
            latest = SuccessfulSetup(_decode_setup_cache(path, host, data), operation, end)
    return latest


PROVIDER_BINDING_FIELDS = frozenset({
    "hosted_node", "hosted_user", "hosted_key", "hosted_bridge", "container_storage",
})


def validate_setup_provider_binding(args: dict[str, Any]) -> list[list[str]]:
    """Validate migration metadata without interpreting guest-setup policies."""
    if not validate_host(args.get("hosted_node")):
        raise ValueError("Invalid saved Proxmox node")
    user = args.get("hosted_user", "root")
    if user is not None and not validate_username(user):
        raise ValueError("Invalid saved Proxmox user")
    if args.get("hosted_key") is not None:
        validate_filesystem_path(args["hosted_key"])
    if args.get("hosted_bridge") is not None:
        validate_network_interface_name(args["hosted_bridge"])
    if args.get("machine_type") not in {"vm", "privileged", "unprivileged"}:
        raise ValueError("Saved setup does not declare a supported Proxmox guest type")
    if args.get("system_hostname"):
        validate_system_hostname(args["system_hostname"])
    if args.get("friendly_name") is not None:
        validate_no_control_characters(args["friendly_name"], "Saved guest name")
    specs = _normalize_nested_specs(args.get("container_storage"))
    if not specs:
        raise ValueError("Saved guest has no storage declaration")
    seen = set()
    for spec in specs:
        if not isinstance(spec, list) or not spec or not all(isinstance(value, str) for value in spec):
            raise ValueError("Invalid saved storage declaration")
        logical = spec[0]
        if logical in seen:
            raise ValueError("Duplicate saved logical disk")
        seen.add(logical)
        if logical == "template":
            if len(spec) not in (1, 2):
                raise ValueError("Invalid saved template storage")
            if len(spec) == 2:
                validate_proxmox_storage_name(spec[1], "Saved template pool")
            continue
        if logical != "root":
            validate_vm_storage_name(logical)
        if len(spec) not in (2, 3):
            raise ValueError("Invalid saved disk declaration")
        if len(spec) == 3:
            validate_proxmox_storage_name(spec[1], "Saved disk pool")
        memory_string_kib(spec[-1], "Saved disk size")
    if "root" not in seen:
        raise ValueError("Saved guest has no root disk declaration")
    return specs


def update_setup_provider_binding(
    host: str,
    *,
    expected: dict[str, Any],
    updates: dict[str, Any],
    system_type: str,
    workspace: str | None = None,
) -> None:
    """Apply a verified migration binding without overwriting concurrent edits.

    Compare only the inspected identity and provider fields. Unrelated current
    arguments and run/history metadata survive. An already applied update is
    accepted so recovery can finish a partially updated set of records.
    """
    if not validate_host(host) or not updates or not updates.keys() <= PROVIDER_BINDING_FIELDS:
        raise ValueError("Invalid setup provider binding update")
    if not updates.keys() <= expected.keys():
        raise ValueError("Provider binding updates require inspected original values")
    if not validate_host(updates.get("hosted_node")) or not validate_username(updates.get("hosted_user")):
        raise ValueError("Invalid destination setup transport")
    if updates.get("hosted_key") is not None:
        validate_filesystem_path(updates["hosted_key"])
    cache_path = _cache_path_for_host(host, workspace)
    with resource_lock("setup-cache", cache_path, wait=True):
        data = _cache_record(cache_path)
        if data is None or data["host"] != host or data["system_type"] != system_type:
            raise ValueError(f"Saved setup identity changed during migration for {host}")
        current = data["args"]
        original = all(current.get(key) == value for key, value in expected.items())
        already_applied = all(
            current.get(key) == updates.get(key, value) for key, value in expected.items()
        )
        if not original and not already_applied:
            raise ValueError(f"Saved setup provider binding changed during migration for {host}")
        current.update(updates)
        validate_setup_provider_binding(current)
        _write_cache_record(cache_path, data)


def _write_history_entry(
    config: SetupConfig,
    *,
    operation: str,
    start_time: float,
    end_time: float,
    success: bool,
) -> None:
    """Persist a completed run entry in the workspace history directory."""

    history_path = _get_history_path_for_run(config.host, operation, end_time)
    history_data: dict[str, Any] = {
        "host": config.host,
        "system_type": config.system_type,
        "operation": operation,
        "args": config.to_dict(),
        "start_time": start_time,
        "end_time": end_time,
        "duration_seconds": max(0.0, end_time - start_time),
        "success": success,
    }
    history_data.update(_get_entrypoint_metadata(operation))

    if config.friendly_name:
        history_data["name"] = config.friendly_name
    if config.tags:
        history_data["tags"] = config.tags

    write_json_atomic(history_path, history_data)


def save_setup_command(
    config: SetupConfig,
    start_time: Optional[float] = None,
    end_time: Optional[float] = None,
    success: Optional[bool] = None,
    *,
    operation: str = "setup",
    checkpoint: bool = False,
    create_only: bool = False,
) -> None:
    """Save a profile or record the result of an attempted setup."""
    cache_path = get_cache_path_for_host(config.host)
    with resource_lock("setup-cache", cache_path, wait=True):
        previous_config = _load_cache_file(cache_path, config.host)
        if create_only and previous_config is not None:
            raise ValueError(f"A saved setup already exists for {config.host}")
        preserve = False
        if checkpoint or success is False:
            # Publish changed builder and delivery profiles after setup succeeds.
            # A first setup can still checkpoint the newly provisioned guest.
            preserve = previous_config is not None and (
                config.build_on is not None or previous_config.build_on is not None
                or config.build_host_enrollment is not None
                or previous_config.build_host_enrollment is not None
            )
            if not preserve:
                try:
                    require_no_pending_build_setup(config.host)
                except BuildSetupRecoveryRequired:
                    preserve = True

        if not preserve:
            cache_data: dict[str, Any] = {
                "host": config.host,
                "system_type": config.system_type,
                "args": config.to_dict(),
            }
            # An interrupted restore has no confirmed effect. Keep the
            # restriction on rebuilds until the operator's --sudo succeeds.
            if ((checkpoint or success is False) and config.no_sudo is False
                    and previous_config is not None and previous_config.no_sudo
                    and previous_config.username == config.username):
                cache_data["args"]["no_sudo"] = True
            cache_data.update(_get_entrypoint_metadata(operation))
            # Preserve controller approvals saved since this run started.
            if start_time is not None:
                previous = _cache_record(cache_path)
                if (previous and previous["system_type"] == config.system_type
                        and previous["args"].get("username") == config.username):
                    from lib.software_requests import save_selection
                    for key, recorded in previous.get("software_additions", {}).items():
                        if recorded >= start_time:
                            kind, name = key.split(":", 1)
                            updated = save_selection({**cache_data["args"], "system_type": config.system_type},
                                                     {"kind": kind, "name": name, "scope": "saved"})
                            updated.pop("system_type")
                            cache_data["args"] = updated
                            cache_data.setdefault("software_additions", {})[key] = recorded

            if config.friendly_name:
                cache_data["name"] = config.friendly_name
            if config.tags:
                cache_data["tags"] = config.tags

            if start_time is not None:
                cache_data["last_start_time"] = start_time
            if end_time is not None:
                cache_data["last_end_time"] = end_time
            if success is not None:
                cache_data["last_success"] = success

            _write_cache_record(cache_path, cache_data)

        if start_time is not None and end_time is not None and success is not None:
            _write_history_entry(
                config,
                operation=operation,
                start_time=start_time,
                end_time=end_time,
                success=success,
            )


def record_software_selection(host: str, profile: str, username: str, parameters: dict) -> None:
    """Merge only an approved software addition into the latest controller record."""
    from lib.software_requests import save_selection
    path = get_cache_path_for_host(host)
    with resource_lock("setup-cache", path, wait=True):
        record = _cache_record(path)
        if (not record or record["host"].lower().rstrip(".") != host.lower().rstrip(".") or record["system_type"] != profile
                or record["args"].get("username") != username):
            raise ValueError("Approved software target differs from this controller's saved setup")
        args = save_selection({**record["args"], "system_type": profile}, parameters)
        del args["system_type"]
        SetupConfig.from_dict(host, profile, args)
        if args != record["args"]:
            additions = {**record.get("software_additions", {}),
                         f'{parameters["kind"]}:{parameters["name"]}': time.time()}
            _write_cache_record(path, {**record, "args": args, "software_additions": additions})


def _rewrite_cached_home_path(value: Any, old_home: str, new_home: str) -> Any:
    """Rewrite one schema-approved path value."""

    if isinstance(value, str) and old_home and (
        value == old_home or value.startswith(old_home + "/")
    ):
        return new_home + value[len(old_home):]
    return value


def _rewrite_cached_home_paths(value: Any, old_home: str, new_home: str) -> Any:
    """Rewrite only path-valued setup fields, leaving metadata and credentials intact."""

    if not isinstance(value, dict):
        return value
    updated = dict(value)
    if "agent_workspace" in updated:
        updated["agent_workspace"] = _rewrite_cached_home_path(
            updated["agent_workspace"], old_home, new_home
        )
    gogs = updated.get("gogs")
    if isinstance(gogs, list) and len(gogs) > 1:
        gogs = list(gogs)
        gogs[1] = _rewrite_cached_home_path(gogs[1], old_home, new_home)
        updated["gogs"] = gogs
    path_indexes = {
        "samba_shares": (2,),
        "smb_mounts": (0,),
        "sync_specs": (0, 1),
        "backup_specs": (0, 1),
        "scrub_specs": (0, 1),
        "deploy_specs": (0,),
        "storage_mounts": (1,),
    }
    for field, indexes in path_indexes.items():
        records = updated.get(field)
        if not isinstance(records, list):
            continue
        rewritten_records = []
        for record in records:
            if not isinstance(record, list):
                rewritten_records.append(record)
                continue
            rewritten = list(record)
            for index in indexes:
                if index < len(rewritten):
                    rewritten[index] = _rewrite_cached_home_path(
                        rewritten[index], old_home, new_home
                    )
            rewritten_records.append(rewritten)
        updated[field] = rewritten_records
    return updated


def rename_setup_command(
    host: str,
    *,
    old_username: str,
    new_username: str,
    old_home: str = "",
    new_home: str = "",
) -> None:
    """Update the current workspace cache after a verified remote rename.

    The cache metadata and historical records are preserved. Only the current
    setup arguments are changed, including path values below the old home.
    """

    if not validate_username(old_username) or not validate_username(new_username):
        raise ValueError("Invalid username in setup-cache rename")
    if old_username == new_username:
        raise ValueError("Setup-cache rename requires different usernames")

    cached = load_setup_command(host)
    if cached is None:
        raise ValueError(f"No cached setup found for {host}")
    cache_path = get_cache_path_for_host(cached.host)
    with resource_lock("setup-cache", cache_path, wait=True):
        cache_data = _cache_record(cache_path)
        if cache_data is None:
            raise ValueError(f"Setup cache disappeared for {cached.host}")

        args = cache_data["args"]
        if args.get("username") != old_username:
            raise ValueError(
                f"Setup cache username mismatch: expected {old_username!r}, "
                f"found {args.get('username')!r}"
            )
        updated_args = _rewrite_cached_home_paths(args, old_home, new_home)
        if not isinstance(updated_args, dict):
            raise ValueError("Setup cache arguments are not an object")
        updated_args["username"] = new_username
        cache_data["args"] = updated_args
        _write_cache_record(cache_path, cache_data)


def _cache_record(path: str) -> dict[str, Any] | None:
    data = read_state_object(path)
    if data is None:
        return None
    validate_setup_cache_structure(path, data)
    validate_setup_cache_identity(path, data["host"])
    return data


def validate_setup_cache_structure(path: str, data: Any) -> None:
    """Check saved metadata before decoding the setup arguments."""
    if (
        not isinstance(data, dict)
        or not isinstance(data.get("host"), str) or not data["host"]
        or not isinstance(data.get("system_type"), str)
        or not isinstance(data.get("args"), dict)
        or ("name" in data and not isinstance(data["name"], str))
        or ("tags" in data and (not isinstance(data["tags"], list) or not all(isinstance(tag, str) for tag in data["tags"])))
    ):
        raise StateReadError(path, "invalid setup cache structure")


def validate_setup_cache_identity(path: str, host: str) -> None:
    """Refuse mismatched generated filenames while allowing legacy filenames."""
    filename = os.path.basename(path)
    if re.fullmatch(r".+_[0-9a-f]{8}\.json", filename) and filename != _cache_filename(host):
        raise StateReadError(path, "saved host does not match the setup cache filename")


def _load_cache_file(cache_path: str, host: str) -> Optional[SetupConfig]:
    data = _cache_record(cache_path)
    if data is None:
        return None
    return _decode_setup_cache(cache_path, host, data)


def _decode_setup_cache(cache_path: str, host: str, data: dict[str, Any]) -> SetupConfig:
    args_dict = dict(data["args"])
    if "name" in data and "friendly_name" not in args_dict:
        args_dict["friendly_name"] = data["name"]
    if "tags" in data and "tags" not in args_dict:
        args_dict["tags"] = data["tags"]
    try:
        config = SetupConfig.from_dict(host, data["system_type"], args_dict)
        if config.friendly_name is not None and not isinstance(config.friendly_name, str):
            raise ValueError("Invalid friendly name")
        if config.tags is not None and (not isinstance(config.tags, list) or not all(isinstance(tag, str) for tag in config.tags)):
            raise ValueError("Invalid tags")
        return config
    except RetiredSetupConfigError as exc:
        raise StateReadError(cache_path, str(exc)) from exc
    except (KeyError, ValueError, TypeError, AttributeError) as exc:
        raise StateReadError(cache_path, "invalid setup arguments") from exc


def _setup_lookup_labels(path: str, record: dict[str, Any]) -> tuple[str | None, list[str]]:
    args = record["args"]
    friendly_name = args.get("friendly_name", record.get("name"))
    tags = args.get("tags", record.get("tags")) or []
    if isinstance(tags, str):
        tags = [tag.strip() for tag in tags.split(",") if tag.strip()]
    if ((friendly_name is not None and not isinstance(friendly_name, str))
            or not isinstance(tags, list) or not all(isinstance(tag, str) for tag in tags)):
        raise StateReadError(path, "invalid setup lookup name or tags")
    return friendly_name, tags


def _find_cache_by_name(name: str, *, require_unique: bool) -> Optional[SetupConfig]:
    """Select a name/tag using lookup metadata before decoding setup policy."""
    needle = name.lower()
    matches: list[tuple[str, str, dict[str, Any]]] = []
    for path, record in iter_setup_cache_records():
        friendly_name, tags = _setup_lookup_labels(path, record)
        if needle == (friendly_name or "").lower() or any(
            needle == tag.lower() for tag in tags
        ):
            matches.append((friendly_name or record["host"], path, record))
    if not matches:
        return None
    if require_unique:
        if len(matches) > 1:
            raise ValueError("Ambiguous saved setup name or tag; use the saved host address")
        _label, path, record = matches[0]
        return _decode_setup_cache(path, record["host"], record)
    # Retain the existing friendly-name/host ordering for shared tags.
    _label, path, record = min(matches, key=lambda match: (match[0].lower(), match[1]))
    config = _load_cache_file(path, record["host"])
    if config is None:
        raise StateReadError(path, "selected setup cache disappeared during lookup")
    return config


def load_setup_command(host: str, *, require_unique: bool = False) -> Optional[SetupConfig]:
    """Prefer an exact host, optionally refusing ambiguous name or tag fallbacks."""
    cache_path = _cache_path_for_host(host)
    if os.path.lexists(cache_path):
        return _load_cache_file(cache_path, host)
    try:
        validate_network_ip(host, "Setup cache address")
    except ValueError:
        return _find_cache_by_name(host, require_unique=require_unique)
    return None


def saved_ssh_login(
    host: str, username: Optional[str], ssh_key: Optional[str],
) -> tuple[str, Optional[str]]:
    """Fill an SSH user and key the operator left out from the host's saved setup."""
    config = load_setup_command(host)
    if config:
        username = username or config.username
        ssh_key = ssh_key or config.ssh_key
    return username or "root", ssh_key


def load_unique_setup_reference(reference: str, *, workspace: str | None = None) -> SetupConfig | None:
    """Decode just the unique case-insensitive host, name or tag match."""
    needle = reference.casefold()
    matches = []
    for path, record in iter_setup_cache_records(workspace):
        friendly_name, tags = _setup_lookup_labels(path, record)
        if any(needle == label.casefold()
               for label in (record["host"], friendly_name, *tags) if label is not None):
            matches.append((path, record))
    if len(matches) > 1:
        raise ValueError("Ambiguous saved setup reference; use a unique saved host, friendly name, or tag")
    if not matches:
        return None
    path, record = matches[0]
    return _decode_setup_cache(path, record["host"], record)


def update_setup_labels(
    reference: str, *, name: str | None = None,
    add_tags: tuple[str, ...] = (), remove_tags: tuple[str, ...] = (),
) -> SetupConfig:
    """Edit only the selected labels on the latest record under its write lock."""
    if name is not None:
        validate_no_control_characters(name, "Setup name")
        if not name.strip():
            raise ValueError("New name must not be blank")
    for tag in (*add_tags, *remove_tags):
        validate_no_control_characters(tag, "Setup tag")
        if not tag or tag.strip() != tag or "," in tag:
            raise ValueError("Pass each nonempty tag as a separate argument")
    selected = load_unique_setup_reference(reference)
    if selected is None:
        raise ValueError(f"No saved setup found matching '{reference}'")
    path = get_cache_path_for_host(selected.host)
    with resource_lock("setup-cache", path, wait=True):
        record = _cache_record(path)
        if record is None or record["host"] != selected.host:
            raise ValueError("Saved setup changed during label edit")
        current = _decode_setup_cache(path, selected.host, record)
        labels = (current.host, current.friendly_name, *(current.tags or []))
        if not any(label and reference.casefold() == label.casefold() for label in labels):
            raise ValueError("Saved setup labels changed during edit")
        if name is not None:
            record["name"] = record["args"]["friendly_name"] = name
        if add_tags or remove_tags:
            tags = list(dict.fromkeys(
                tag for tag in [*(current.tags or []), *add_tags] if tag not in remove_tags
            ))
            record["args"]["tags"] = ",".join(tags) or None
            if tags:
                record["tags"] = tags
            else:
                record.pop("tags", None)
        updated = _decode_setup_cache(path, selected.host, record)
        _write_cache_record(path, record)
        return updated


def load_all_setup_commands(workspace: Optional[str] = None) -> list[SetupConfig]:
    """Load all saved configurations; incomplete inventories fail explicitly."""
    cache_dir = get_setup_cache_dir(workspace)
    if not os.path.exists(cache_dir):
        return []
    configs = []
    for filename in sorted(os.listdir(cache_dir)):
        if not filename.endswith(".json"):
            continue
        path = os.path.join(cache_dir, filename)
        data = _cache_record(path)
        if data is None:
            raise StateReadError(path, "cache disappeared during inventory")
        config = _load_cache_file(path, data["host"])
        if config is None:
            raise StateReadError(path, "cache disappeared during inventory")
        configs.append(config)
    return sorted(configs, key=lambda config: (config.friendly_name or config.host).lower())


def iter_setup_cache_records(workspace: Optional[str] = None) -> Iterator[tuple[str, dict[str, Any]]]:
    """Read structural records; callers validate the fields their operation uses."""
    cache_dir = get_setup_cache_dir(workspace)
    if not os.path.exists(cache_dir):
        return
    try:
        filenames = sorted(os.listdir(cache_dir))
    except OSError as exc:
        raise StateReadError(cache_dir, "unreadable setup cache directory") from exc
    for filename in filenames:
        if not filename.endswith(".json"):
            continue
        path = os.path.join(cache_dir, filename)
        record = _cache_record(path)
        if record is None:
            raise StateReadError(path, "cache disappeared during inventory")
        yield path, record


def _inventory_record(path: str, record: dict[str, Any]) -> dict[str, Any]:
    """Use the same display labels for inventory and subsequent comparisons."""
    name, tags = _setup_lookup_labels(path, record)
    if name:
        record["name"] = name
    else:
        record.pop("name", None)
    if tags:
        record["tags"] = tags
    else:
        record.pop("tags", None)
    return record


def load_all_setup_cache_records(workspace: Optional[str] = None, *,
                                 pattern: str | None = None) -> list[dict[str, Any]]:
    """Filter by saved host, name or tag before validating matched profiles."""
    needle = pattern.lower() if pattern else None
    records: list[dict[str, Any]] = []
    for path, data in iter_setup_cache_records(workspace):
        record = _inventory_record(path, data)
        if needle and not any(needle in label.lower() for label in (
            record["host"], record.get("name", ""), *record.get("tags", []),
        )):
            continue
        _decode_setup_cache(path, record["host"], record)
        records.append(record)
    return records


def remove_setup_command(expected: dict[str, Any], *, retire: Callable[[], None] | None = None) -> None:
    """Delete only the saved profile that was selected for removal.

    ``retire`` cleans up after the machine first, so a failure keeps the profile
    and the same command can run again.
    """
    host = expected["host"]
    path = get_cache_path_for_host(host)
    with resource_lock("setup-cache", path, wait=True):
        current = _cache_record(path)
        if current is None or _inventory_record(path, current) != expected:
            raise ValueError("Saved setup changed or disappeared since selection")
        if retire is not None:
            retire()
        if not remove_file_durable(path):
            raise ValueError("Saved setup disappeared during removal")


def _merge_selected_deploy_specs(
    cached: list[list[str]] | None, patched: list[list[str]],
) -> list[list[str]]:
    """Replace explicitly patched destinations for an effective selected builder."""
    def destinations(specs: list[list[str]] | None) -> Iterator[tuple[str, str]]:
        validate_deploy_specs(specs)
        for targets, source in specs or []:
            for raw in targets.split(","):
                domain, path = parse_deploy_spec(raw.strip())
                if domain is None:
                    raise ValueError("Build destination requires a literal domain")
                path = validate_nginx_path(path).rstrip("/")
                yield domain.lower().removesuffix(".") + path, source

    replacements: dict[str, str] = {}
    for destination, source in destinations(patched):
        if destination in replacements and replacements[destination] != source:
            raise ValueError(f"Conflicting deploy sources for destination {destination}")
        replacements[destination] = source

    # Remove every old selection for touched destinations, including aliases
    # and destinations that shared a comma-separated declaration with siblings.
    retained = dict.fromkeys(
        (destination, source) for destination, source in destinations(cached)
        if destination not in replacements
    )
    return [[destination, source] for destination, source in (
        *retained, *replacements.items(),
    )]


def merge_setup_configs(
    cached_config: SetupConfig,
    new_config: SetupConfig,
    *,
    preserve_keys: set[str] | None = None,
) -> SetupConfig:
    merged_dict = asdict(cached_config)
    new_dict = asdict(new_config)
    preserve_keys = set(preserve_keys or ())
    if "is_build_server" in preserve_keys:
        preserve_keys.add("disable_build_host")
    if "enable_github_runner" in preserve_keys:
        preserve_keys.add("disable_github_runner")

    if not {"build_on", "clear_build_on", "artifact_deployments"}.intersection(
        preserve_keys
    ):
        if new_config.clear_build_on:
            merged_dict["build_on"] = None
            merged_dict["clear_build_on"] = True
            merged_dict["artifact_deployments"] = False
        elif new_config.build_on is not None:
            merged_dict["build_on"] = new_config.build_on
            merged_dict["clear_build_on"] = False
            merged_dict["artifact_deployments"] = True
        elif new_config.artifact_deployments:
            merged_dict["artifact_deployments"] = True
            merged_dict["clear_build_on"] = False

    # Selecting passwordless sudo is an explicit request for the capable,
    # non-hardened posture. SetupConfig still rejects callers that explicitly
    # combine this option with either hardened mode.
    if new_config.nopasswd:
        merged_dict["harden_agent"] = False
        merged_dict["harden_user"] = False
    
    for key, value in new_dict.items():
        if key in ('host', 'system_type'):
            continue

        if key in {"build_on", "clear_build_on", "artifact_deployments"}:
            continue

        if key in {"ssh_access_sources", "clear_ssh_access_sources"}:
            continue

        if key == "disable_build_target" and not new_config.disable_build_target and new_config.build_target_enrollment is None:
            continue

        if key in preserve_keys:
            continue

        if key == 'deploy_specs' and key in merged_dict:
            if merged_dict["build_on"] is not None and value is not None:
                merged_dict[key] = _merge_selected_deploy_specs(merged_dict[key], value)
            elif merged_dict[key] is None:
                merged_dict[key] = value
            elif value is not None:
                existing_deploys = {(spec[0], spec[1]) for spec in merged_dict[key]}
                for deploy_spec in value:
                    deploy_tuple = (deploy_spec[0], deploy_spec[1])
                    if deploy_tuple not in existing_deploys:
                        merged_dict[key].append(deploy_spec)
                        existing_deploys.add(deploy_tuple)
        elif key == 'deploy_antistatic_admin':
            if value is not None:
                admin_by_domain = dict(merged_dict[key] or [])
                admin_by_domain.update(value)
                merged_dict[key] = [[domain, user] for domain, user in admin_by_domain.items()]
        elif key == 'samba_shares' and key in merged_dict:
            if merged_dict[key] is None:
                merged_dict[key] = value
            elif value is not None:
                existing_shares = {tuple(share) for share in merged_dict[key]}
                for share_spec in value:
                    share_tuple = tuple(share_spec)
                    if share_tuple not in existing_shares:
                        merged_dict[key].append(share_spec)
                        existing_shares.add(share_tuple)
        elif key == 'share_credentials' and key in merged_dict:
            if merged_dict[key] is None:
                merged_dict[key] = value
            elif value is not None:
                merged_credentials = {
                    credential_spec[0]: credential_spec
                    for credential_spec in merged_dict[key]
                    if credential_spec and len(credential_spec) >= 2
                }
                for credential_spec in value:
                    if credential_spec and len(credential_spec) >= 2:
                        merged_credentials[credential_spec[0]] = credential_spec
                merged_dict[key] = list(merged_credentials.values())
        elif key in {'git_credentials', 'git_ca_certificates'}:
            if new_config.clear_git_credentials:
                merged_dict[key] = None
            elif value is not None:
                merged_specs = {
                    spec[0]: list(spec)
                    for spec in merged_dict.get(key) or []
                    if spec and len(spec) == 2
                }
                for spec in value:
                    if spec and len(spec) == 2:
                        merged_specs[spec[0]] = list(spec)
                merged_dict[key] = list(merged_specs.values()) or None
        elif key == 'tags':
            if value is not None:
                merged_dict[key] = value
        elif key == 'publishing_tools' and value is not None:
            merged_dict[key] = list(dict.fromkeys([*(merged_dict[key] or []), *value]))
        elif value is not None:
            merged_dict[key] = value

    if new_config.disable_web_panel and not new_config.integrated_broker:
        merged_dict["integrated_broker"] = False
    if new_config.integrated_broker:
        # An explicit integrated selection replaces the standalone listener.
        merged_dict["privilege_broker_port"] = None
        merged_dict["privilege_broker_auth"] = None

    if not {"ssh_access_sources", "clear_ssh_access_sources"}.intersection(preserve_keys):
        if new_config.clear_ssh_access_sources:
            merged_dict["ssh_access_sources"] = None
            merged_dict["clear_ssh_access_sources"] = True
        elif new_config.ssh_access_sources is not None:
            merged_dict["ssh_access_sources"] = new_config.ssh_access_sources
            merged_dict["clear_ssh_access_sources"] = False

    if new_config.system_type == "server_github_runner" or new_config.enable_github_runner:
        # These fields form one validated scope; switching away from multiple
        # repositories must clear the previous list even when the new one is None.
        for field in ("ci_repository", "ci_repositories", "ci_organization", "ci_runner_group"):
            merged_dict[field] = new_dict[field]

    if new_config.disable_github_runner:
        merged_dict["enable_github_runner"] = False
        merged_dict["disable_github_runner"] = True
        # The dedicated profile still needs its validated scope while disabled,
        # including after a saved configuration is loaded or patched again.
        if cached_config.system_type != "server_github_runner":
            for field in ("ci_repository", "ci_organization", "ci_runner_group"):
                merged_dict[field] = ""
            for field in ("ci_repositories", "ci_allowed_users", "ci_labels"):
                merged_dict[field] = None
        for field in ("ci_registration_token", "ci_registration_token_file"):
            merged_dict[field] = None
        merged_dict["ci_register_with_gh"] = False
        merged_dict["ci_registration_payload"] = False

    if new_config.disable_syncthing:
        merged_dict["enable_syncthing"] = False
        merged_dict["disable_syncthing"] = True
        merged_dict["syncthing_admin"] = None

    if new_config.disable_web_interface:
        # The merge preserves omitted values. Disabling T3 also clears the
        # saved listener and portal settings that require an active interface.
        for field in (
            "web_interfaces", "web_interface_host", "web_interface_port",
            "device_pairing_providers", "device_pairing_port",
        ):
            merged_dict[field] = new_dict[field]

    if not merged_dict["enable_rdp"]:
        # Turning RDP off also clears its saved policy, which requires RDP.
        for field in (
            "rdp_allowed_sources", "rdp_audio", "rdp_bind_address", "rdp_clipboard",
            "rdp_drive_redirection", "rdp_existing_password", "rdp_idle_timeout",
        ):
            merged_dict[field] = new_dict[field]

    if new_config.disable_build_host:
        merged_dict["is_build_server"] = False
        merged_dict["build_host_enrollment"] = None
        merged_dict["disable_build_host"] = True
        merged_dict["enable_webhook_builds"] = False
    elif new_config.is_build_server and "is_build_server" not in preserve_keys:
        merged_dict["is_build_server"] = True
        merged_dict["disable_build_host"] = False

    if new_config.disable_build_target:
        merged_dict["build_target_enrollment"] = None
        merged_dict["disable_build_target"] = True
    elif new_config.build_target_enrollment is not None:
        merged_dict["disable_build_target"] = False

    # An explicit off clears a previously saved homepage and destination list.
    # Explicit nonempty homepage settings with off are rejected before merging.
    if new_config.kiosk_mode == "off" and "kiosk_mode" not in preserve_keys:
        merged_dict["kiosk_url"] = None
        merged_dict["kiosk_destinations"] = []

    # GitHub sources are alternatives, not fields to accumulate on a patch.
    github_sources = ("git_auth_file", "git_auth_token", "git_auth_credential")
    github_file_selected = any(
        isinstance(spec, (list, tuple)) and len(spec) == 2 and spec[0] == "gh"
        for spec in new_config.agent_auth_files or []
    )
    if (
        new_config.disable_git_auth
        or any(new_dict[field] is not None for field in github_sources)
        or github_file_selected
    ):
        for field in github_sources:
            merged_dict[field] = new_dict[field]
        merged_dict["disable_git_auth"] = new_config.disable_git_auth
    
    from lib.headscale.config import merge_headscale_settings

    merged_dict.update(merge_headscale_settings(cached_config, new_config, preserve_keys=preserve_keys))
    return SetupConfig(**merged_dict)

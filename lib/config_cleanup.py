#!/usr/bin/env python3
"""Inspect and remove obsolete local basaltwater configuration state."""

from __future__ import annotations

import hashlib
from contextlib import ExitStack
import json
import os
import stat
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional

from lib.atomic_io import (
    DEFAULT_JSON_MAX_BYTES, _fsync_directory, parse_json, read_regular_file,
    remove_file_durable, write_bytes_atomic, write_json_atomic,
)
from lib.cache import (
    _cache_path_for_host, _decode_setup_cache, validate_setup_cache_identity,
    validate_setup_cache_structure,
)
from lib.concurrency import resource_lock
from lib.proxmox.hosts import (
    PROXMOX_HOST_SCHEMA_VERSION,
    ProxmoxHost,
    _validate_host_record,
    get_proxmox_hosts_path,
)
from lib.state_read import StateReadError, validate_state_version
from lib.types import JSON
from lib.validation import validate_workspace_dir
from lib.validators import validate_host
from lib.workspace import get_setup_cache_dir, normalize_workspace_dir


@dataclass(frozen=True)
class CleanupFinding:
    """A local state item that is obsolete or needs manual attention."""

    category: str
    path: str
    reason: str
    action: str
    record_index: Optional[int] = None
    fingerprint: str = ""


@dataclass
class CleanupPlan:
    """The state changes identified by a cleanup inspection."""

    setup_findings: list[CleanupFinding] = field(default_factory=list)
    proxmox_findings: list[CleanupFinding] = field(default_factory=list)

    @property
    def findings(self) -> list[CleanupFinding]:
        return [*self.setup_findings, *self.proxmox_findings]

    @property
    def actionable_findings(self) -> list[CleanupFinding]:
        return [finding for finding in self.findings if finding.action != "manual"]


def _same_host(left: str, right: str) -> bool:
    return left.strip().lower().rstrip(".") == right.strip().lower().rstrip(".")


def _read_cleanup_file(path: str) -> bytes:
    return read_regular_file(path, max_bytes=DEFAULT_JSON_MAX_BYTES, label="Cleanup")


def _parse_cleanup_file(path: str, content: bytes) -> JSON:
    try:
        return parse_json(content)
    except (json.JSONDecodeError, UnicodeDecodeError):
        # A syntactically broken file can be backed up and removed as a unit.
        raise
    except ValueError as exc:
        # Never choose between duplicate keys or rewrite a lossy numeric value.
        raise StateReadError(path, "JSON requires manual review") from exc


def _setup_cache_findings(
    workspace: str,
    target_host: Optional[str],
) -> list[CleanupFinding]:
    cache_dir = get_setup_cache_dir(workspace)
    if os.path.islink(cache_dir):
        raise ValueError(f"Refusing symlinked setup cache directory: {cache_dir}")
    if not os.path.isdir(cache_dir):
        return []

    findings: list[CleanupFinding] = []
    try:
        entries = sorted(os.scandir(cache_dir), key=lambda entry: entry.name)
    except OSError as exc:
        raise ValueError(f"Could not inspect setup cache: {cache_dir}") from exc

    target_cache_path = (
        _cache_path_for_host(target_host, workspace)
        if target_host is not None
        else None
    )
    for entry in entries:
        if not entry.name.endswith(".json") or not entry.is_file(follow_symlinks=False):
            continue
        cache_path = entry.path
        content = _read_cleanup_file(cache_path)
        fingerprint = hashlib.sha256(content).hexdigest()
        try:
            data = _parse_cleanup_file(cache_path, content)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            if target_cache_path is not None and cache_path != target_cache_path:
                continue
            findings.append(
                CleanupFinding(
                    category="setup cache",
                    path=cache_path,
                    reason=str(exc),
                    action="remove",
                    fingerprint=fingerprint,
                )
            )
            continue

        cached_host = data.get("host") if isinstance(data, dict) else None
        if target_host is not None and not (
            (isinstance(cached_host, str) and _same_host(cached_host, target_host))
            or cache_path == target_cache_path
        ):
            continue
        # A newer format or a misplaced setup is not evidence of obsolescence.
        if isinstance(data, dict):
            validate_state_version(cache_path, data)
        if isinstance(cached_host, str) and cached_host:
            validate_setup_cache_identity(cache_path, cached_host)
        try:
            validate_setup_cache_structure(cache_path, data)
            _decode_setup_cache(cache_path, data["host"], data)
        except StateReadError as exc:
            findings.append(
                CleanupFinding(
                    category="setup cache",
                    path=cache_path,
                    reason=exc.reason,
                    action="remove",
                    fingerprint=fingerprint,
                )
            )
        except (RuntimeError, OSError, LookupError, ArithmeticError) as exc:
            raise StateReadError(cache_path, "could not complete setup validation") from exc
    return findings


def _proxmox_findings(
    workspace: str,
    target_host: Optional[str],
) -> list[CleanupFinding]:
    registry_path = get_proxmox_hosts_path(workspace)
    if not os.path.lexists(registry_path):
        return []

    content = _read_cleanup_file(registry_path)
    fingerprint = hashlib.sha256(content).hexdigest()
    try:
        raw = _parse_cleanup_file(registry_path, content)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        if target_host is not None:
            raise StateReadError(registry_path, "cannot identify the requested node") from exc
        return [
            CleanupFinding(
                category="Proxmox registry",
                path=registry_path,
                reason=f"registry cannot be parsed: {exc}",
                action="reset_registry",
                fingerprint=fingerprint,
            )
        ]

    if not isinstance(raw, list):
        raise StateReadError(registry_path, "unrecognized Proxmox registry format")

    findings: list[CleanupFinding] = []
    target_matched = False
    for index, entry in enumerate(raw):
        # Even a targeted cleanup reserializes every retained record.
        if isinstance(entry, dict) and "schema_version" in entry:
            version = entry["schema_version"]
            if type(version) is not int or version > PROXMOX_HOST_SCHEMA_VERSION:
                raise StateReadError(registry_path, f"unsupported schema version at record {index}")
        if target_host is not None:
            if not isinstance(entry, dict):
                continue
            name = entry.get("name")
            address = entry.get("address")
            if not (
                (isinstance(name, str) and _same_host(name, target_host))
                or (isinstance(address, str) and _same_host(address, target_host))
            ):
                continue
            if target_matched:
                raise StateReadError(registry_path, "multiple records match the requested node")
            target_matched = True
        try:
            if not isinstance(entry, dict):
                raise ValueError("record must be a JSON object")
            host = ProxmoxHost.from_dict(entry)
            _validate_host_record(host)
        except (TypeError, ValueError) as exc:
            findings.append(
                CleanupFinding(
                    category="Proxmox registry",
                    path=registry_path,
                    reason=str(exc),
                    action="remove_record",
                    record_index=index,
                    fingerprint=fingerprint,
                )
            )
    return findings


def inspect_cleanup(
    workspace: Optional[str] = None,
    *,
    target_host: Optional[str] = None,
    include_setup_cache: bool = True,
    include_proxmox_registry: bool = True,
) -> CleanupPlan:
    """Find obsolete state without changing the workspace."""

    workspace_path = normalize_workspace_dir(workspace)
    if target_host is not None and not validate_host(target_host):
        raise ValueError(f"Invalid host: {target_host}")
    return CleanupPlan(
        setup_findings=(
            _setup_cache_findings(workspace_path, target_host)
            if include_setup_cache
            else []
        ),
        proxmox_findings=(
            _proxmox_findings(workspace_path, target_host)
            if include_proxmox_registry
            else []
        ),
    )


def _backup_directory(workspace: str) -> str:
    parent = os.path.join(workspace, "cleanup-backups")
    os.makedirs(parent, mode=0o700, exist_ok=True)
    info = os.lstat(parent)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError(f"Unsafe cleanup backup directory: {parent}")
    _fsync_directory(workspace)
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    candidate = os.path.join(parent, timestamp)
    suffix = 0
    while True:
        try:
            os.makedirs(candidate, mode=0o700, exist_ok=False)
            _fsync_directory(parent)
            return candidate
        except FileExistsError:
            suffix += 1
            candidate = os.path.join(parent, f"{timestamp}-{suffix}")


def _verified_content(finding: CleanupFinding) -> bytes:
    content = _read_cleanup_file(finding.path)
    if hashlib.sha256(content).hexdigest() != finding.fingerprint:
        raise ValueError(f"Cleanup file changed after inspection; inspect again: {finding.path}")
    return content


def _backup_files(findings: list[CleanupFinding], workspace: str) -> str:
    backup_dir = _backup_directory(workspace)
    for finding in findings:
        relative_path = os.path.relpath(finding.path, workspace)
        if relative_path == '..' or relative_path.startswith('../') or os.path.isabs(relative_path):
            raise ValueError(f"Cleanup path is outside workspace: {finding.path}")
        destination = os.path.join(backup_dir, relative_path)
        write_bytes_atomic(destination, _verified_content(finding), mode=0o600)
        if hashlib.sha256(_read_cleanup_file(destination)).hexdigest() != finding.fingerprint:
            raise ValueError(f"Unable to verify cleanup backup: {destination}")
    return backup_dir


def _remove_setup_findings(findings: list[CleanupFinding]) -> None:
    for finding in findings:
        if finding.action != "remove":
            continue
        _verified_content(finding)
        if not remove_file_durable(finding.path):
            raise ValueError(f"Setup disappeared during cleanup: {finding.path}")


def _remove_proxmox_findings(findings: list[CleanupFinding]) -> None:
    if not findings:
        return
    registry = findings[0]
    content = _verified_content(registry)
    retained = []
    if registry.action != "reset_registry":
        invalid_indexes = {item.record_index for item in findings if item.action == "remove_record"}
        if not invalid_indexes:
            return
        raw = parse_json(content)
        if not isinstance(raw, list):
            raise ValueError("Expected a Proxmox registry array")
        retained = [entry for index, entry in enumerate(raw) if index not in invalid_indexes]
    write_json_atomic(registry.path, retained, mode=0o600, sort_keys=True,
                      max_bytes=DEFAULT_JSON_MAX_BYTES)


def _print_plan(plan: CleanupPlan, target_host: Optional[str]) -> None:
    scope = f" for {target_host}" if target_host else ""
    if not plan.findings:
        print(f"No obsolete local configuration found{scope}.")
        return
    print(f"Cleanup findings{scope}:")
    for finding in plan.findings:
        location = finding.path
        if finding.record_index is not None:
            location += f" record {finding.record_index}"
        print(f"  - {finding.category}: {location}")
        print(f"    {finding.reason}")


def run_cleanup(
    target_host: Optional[str] = None,
    *,
    workspace: Optional[str] = None,
    include_setup_cache: bool = True,
    include_proxmox_registry: bool = True,
    dry_run: bool = False,
    assume_yes: bool = False,
) -> int:
    """Inspect and, after confirmation, remove obsolete local state."""

    try:
        workspace_path = normalize_workspace_dir(workspace)
        validate_workspace_dir(workspace_path)
        plan = inspect_cleanup(
            workspace_path,
            target_host=target_host,
            include_setup_cache=include_setup_cache,
            include_proxmox_registry=include_proxmox_registry,
        )
    except (OSError, ValueError) as exc:
        print(f"Error: {exc}")
        return 1

    _print_plan(plan, target_host)
    if not plan.findings or dry_run:
        if dry_run and plan.findings:
            print("Dry run: no files changed.")
        return 0

    if not assume_yes:
        if not sys.stdin.isatty():
            print("Error: cleanup requires --yes when stdin is not interactive.")
            return 1
        try:
            response = input("Remove these obsolete configuration items? [y/N] ")
        except EOFError:
            return 1
        if response.strip().lower() not in {"y", "yes"}:
            print("Cleanup cancelled.")
            return 1

    actionable = plan.actionable_findings
    # A registry can have many obsolete entries sharing a single file.
    files = {item.path: item for item in actionable}
    backup_dir = None
    try:
        with ExitStack() as locks:
            resources = [
                ('proxmox-hosts' if finding.category == 'Proxmox registry' else 'setup-cache', finding.path)
                for finding in files.values()
            ]
            for namespace, path in sorted(resources):
                locks.enter_context(resource_lock(namespace, path, wait=True))
            for finding in files.values():
                _verified_content(finding)
            backup_dir = _backup_files(list(files.values()), workspace_path)
            for finding in files.values():
                _verified_content(finding)
            _remove_proxmox_findings(plan.proxmox_findings)
            _remove_setup_findings(plan.setup_findings)
    except (OSError, RuntimeError, TypeError, ValueError, RecursionError) as exc:
        print(f"Error: cleanup stopped: {exc}")
        if backup_dir:
            print(f"Backup: {backup_dir}")
        return 1

    print(f"Removed {len(actionable)} obsolete configuration item(s).")
    print(f"Backup: {backup_dir}")
    return 0


__all__ = ["CleanupFinding", "CleanupPlan", "inspect_cleanup", "run_cleanup"]

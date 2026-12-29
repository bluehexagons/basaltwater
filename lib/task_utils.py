"""Shared utilities for scheduled tasks (sync, scrub, etc)."""

from __future__ import annotations
import os
import pwd
import re
import stat
import subprocess
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass
from typing import Any, TYPE_CHECKING
from lib.mount_utils import is_path_under_mnt
from lib.validation import validate_filesystem_path

if TYPE_CHECKING:
    from lib.config import SetupConfig
    from lib.runtime_config import RuntimeConfig


VALID_FREQUENCIES = ['hourly', 'daily', 'weekly', 'biweekly', 'monthly', 'bimonthly']
MAX_RESTORE_POINTS = 1000


@dataclass(frozen=True)
class BackupOptions:
    """Trailing ``--backup`` options; the default is a mirror without ``.git``."""

    keep: int = 0
    include_git: bool = False

    def fields(self) -> list[str]:
        """Return the canonical declaration fields."""
        return ([f"keep={self.keep}"] if self.keep else []) + (["git=include"] if self.include_git else [])


def parse_backup_options(values: Sequence[str]) -> BackupOptions:
    """Parse the options after SOURCE DESTINATION INTERVAL."""
    options: dict[str, Any] = {}
    for value in values:
        if match := re.fullmatch(r"keep=([1-9][0-9]{0,3})", value):
            name, setting = "keep", int(match[1])
            if setting > MAX_RESTORE_POINTS:
                raise ValueError(f"Backups can keep at most {MAX_RESTORE_POINTS} restore points")
        elif value == "git=include":
            name, setting = "include_git", True
        else:
            raise ValueError(f"Unknown backup option {value!r}. Use keep=N or git=include")
        if name in options:
            raise ValueError(f"Backup option repeated: {value}")
        options[name] = setting
    return BackupOptions(**options)


def validate_sync_paths(source: str, destination: str, *, resolve: bool = True) -> None:
    """Reject mirrors whose deletion or recursion could affect their source."""
    for path in (source, destination):
        validate_filesystem_path(path)
        if not os.path.isabs(path):
            raise ValueError(f"Sync path must be absolute: {path}")
    normalize = os.path.realpath if resolve else os.path.abspath
    source_root, destination_root = normalize(source), normalize(destination)
    if os.path.commonpath([source_root, destination_root]) in {source_root, destination_root}:
        raise ValueError("Sync source and destination must not be equal or nested")


def configured_storage_mounts(config: Any) -> list[str]:
    """Normalize declared mounts without following potentially unsafe aliases."""
    roots: list[str] = []
    for name, index in (("smb_mounts", 0), ("storage_mounts", 1)):
        specs = getattr(config, name, None)
        if specs is None:
            continue
        if not isinstance(specs, (list, tuple)):
            raise ValueError(f"Invalid configured {name}")
        for spec in specs:
            if (not isinstance(spec, (list, tuple)) or len(spec) <= index
                    or not isinstance(spec[index], str)):
                raise ValueError(f"Invalid configured {name} declaration")
            roots.append(spec[index])
    for root in roots:
        validate_filesystem_path(root)
        if not os.path.isabs(root):
            raise ValueError(f"Configured mount must be absolute: {root}")
    return sorted({os.path.abspath(root) for root in roots})


def _storage_mount_available(root: str, mounted_roots: frozenset[str] | None) -> bool:
    """Use an isolated worker's mount table when supplied (excluding autofs)."""
    return root in mounted_roots if mounted_roots is not None else os.path.ismount(root)


def validate_configured_storage_mounts(
    path: str, config: Any, *, mounted_roots: frozenset[str] | None = None,
) -> None:
    """Require the exact declared mount, including access through aliases."""
    paths = {os.path.abspath(path), os.path.realpath(path)}
    for root in configured_storage_mounts(config):
        resolved = os.path.realpath(root)
        if any(os.path.commonpath([candidate, mount]) == mount
               for candidate in paths for mount in {root, resolved}):
            if resolved != root or not _storage_mount_available(root, mounted_roots):
                raise RuntimeError(f"Required configured mount is unavailable: {root}")


def unavailable_sync_subtrees(
    source: str, destination: str, config: Any, *, mounted_roots: frozenset[str] | None = None,
) -> tuple[str, ...]:
    """Preserve offline nested mounts on both sides of a recursive mirror."""
    endpoints = {os.path.abspath(path) for path in (source, destination)}
    endpoints.update(os.path.realpath(path) for path in (source, destination))
    excluded: set[str] = set()
    for root in configured_storage_mounts(config):
        resolved = os.path.realpath(root)
        relatives = {
            os.path.relpath(candidate, endpoint)
            for endpoint in endpoints for candidate in {root, resolved}
            if candidate != endpoint and os.path.commonpath([candidate, endpoint]) == endpoint
        }
        if relatives and (resolved != root or not _storage_mount_available(root, mounted_roots)):
            excluded.update(relatives)
    return tuple(sorted(excluded))


def validate_frequency(frequency: str, label: str = "frequency") -> None:
    """Validate frequency parameter.
    
    Args:
        frequency: Frequency to validate
        label: Label for error messages
        
    Raises:
        ValueError: If frequency is invalid
    """
    if frequency not in VALID_FREQUENCIES:
        raise ValueError(
            f"Invalid {label} '{frequency}'. "
            f"Must be one of: {', '.join(VALID_FREQUENCIES)}"
        )


def check_path_on_smb_mount(path: str, config: SetupConfig) -> bool:
    """Check if path is on an SMB mount."""
    return _check_path_on_smb_mount_list(path, config.smb_mounts or [])


def _check_path_on_smb_mount_list(path: str, smb_mounts: list[list[str]] | None) -> bool:
    """Check if path matches any SMB mount in the list.

    This is the shared implementation used by both SetupConfig-based
    and dict-based config loaders.
    """
    if not smb_mounts:
        return False
    for mount_spec in smb_mounts:
        mountpoint = mount_spec[0]
        if path.startswith(mountpoint + '/') or path == mountpoint:
            return True
    return False


def create_directory(path: str) -> None:
    """Create a directory for a scheduled job, and any missing parents.

    Each new directory belongs to the owner of the one that holds it. Jobs run
    as root, so a login user that owned the directory above a destination could
    replace the destination and redirect the job.
    """
    path = os.path.abspath(path)
    missing = []
    while not os.path.lexists(path):
        missing.append(path)
        path = os.path.dirname(path)
    if not os.path.isdir(path):
        raise NotADirectoryError(f"Path exists but is not a directory: {path}")
    holder = os.stat(path)
    for directory in reversed(missing):
        os.mkdir(directory, mode=0o755)
        descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            # Jobs from the web panel run with a private umask. Network
            # filesystems can set owners and permissions themselves.
            with suppress(OSError):
                os.fchmod(descriptor, 0o755)
            info = os.fstat(descriptor)
            if (info.st_uid, info.st_gid) != (holder.st_uid, holder.st_gid):
                with suppress(OSError):
                    os.fchown(descriptor, holder.st_uid, holder.st_gid)
        finally:
            os.close(descriptor)


# Containers show this owner for directories of the host, which no account inside controls.
_UNMAPPED_ID = 65534


def account_may(permission: str, path: str, uid: int) -> bool:
    """Return whether an account has a permission on a path: ``r``, ``w`` or ``x``."""
    try:
        account = pwd.getpwuid(uid)
        gid, groups = account.pw_gid, os.getgrouplist(account.pw_name, account.pw_gid)
    except KeyError:
        gid, groups = _UNMAPPED_ID, []
    return subprocess.run(
        ["/usr/bin/test", f"-{permission}", path], user=uid, group=gid, extra_groups=groups,
        cwd="/", env={}, stdin=subprocess.DEVNULL, timeout=5, check=False,
    ).returncode == 0


def refuse_foreign_links(path: str, resolved: str, permission: str) -> None:
    """Stop root from following a link to a directory that its owner may not use.

    An account that controls part of ``path`` can point it anywhere. Following
    it would let that account read or change files through a job run by root.
    """
    path = os.path.abspath(path)
    if resolved == path:
        return
    owners: set[int] = set()
    seen: set[str] = set()
    pending = [path]
    while pending:
        current = pending.pop()
        while current not in seen:
            seen.add(current)
            info = os.lstat(current)
            owners.add(info.st_uid)
            parent = os.path.dirname(current)
            if stat.S_ISLNK(info.st_mode):
                pending.append(os.path.normpath(os.path.join(os.path.realpath(parent), os.readlink(current))))
            current = parent
    for uid in sorted(owners - {0, os.geteuid(), _UNMAPPED_ID}):
        if not account_may(permission, resolved, uid):
            raise PermissionError(f"{path} leads to {resolved}, which the account that controls the link may not use. "
                                  "Name the real directory instead")


def get_all_storage_paths(config: "SetupConfig | RuntimeConfig") -> list[str]:
    """Get all unique paths from sync and scrub specs.

    Args:
        config: Setup configuration containing sync_specs and scrub_specs

    Returns:
        List of unique paths from all storage specs
    """
    paths: set[str] = set()

    # Collect paths from sync specs (source and destination)
    for spec in getattr(config, "sync_specs", None) or []:
        if len(spec) >= 2:
            paths.add(spec[0])  # source
            paths.add(spec[1])  # destination

    for spec in getattr(config, "backup_specs", []) or []:
        if len(spec) >= 2:
            paths.add(spec[0])
            paths.add(spec[1])

    # Collect paths from scrub specs (directory and database)
    for spec in getattr(config, "scrub_specs", None) or []:
        if len(spec) >= 2:
            paths.add(spec[0])  # directory
            paths.add(spec[1])  # database

    return sorted(list(paths))


def needs_mount_check(path: str, config: "SetupConfig | RuntimeConfig | dict") -> bool:
    """Check if a path needs mount validation.

    Args:
        path: Path to check
        config: Setup configuration (SetupConfig object, dict, or RuntimeConfig)

    Returns:
        True if path is under /mnt or on an SMB mount
    """
    if is_path_under_mnt(path):
        return True

    # Handle different config types
    # Use getattr to safely access smb_mounts regardless of type
    smb_mounts = getattr(config, 'smb_mounts', None)
    if smb_mounts is None and isinstance(config, dict):
        smb_mounts = config.get('smb_mounts')

    if _check_path_on_smb_mount_list(path, smb_mounts):
        return True
    return False

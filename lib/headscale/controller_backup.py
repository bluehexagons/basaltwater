"""Keep private network snapshots on the controller and put them back."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import stat
import tempfile

from lib.atomic_io import fsync_tree, parse_json, rename_path_durable, write_bytes_atomic
from lib.concurrency import resource_lock
from lib.headscale.backup import pack, unpack
from lib.headscale.management import ManagementBinding, _control, _path, resolve_management
from lib.headscale.transport import exchange
from lib.setup_directories import check_directory_path
from lib.workspace import normalize_workspace_dir

KEEP = 10
MAX_AGE = timedelta(days=7)
STAMP = "%Y%m%dT%H%M%SZ"
DEVICES = "devices.json"
CERTIFICATES = "certificates.json"  # Requests of certified machines; nothing in them is secret.
FILES = ("config.yaml", "policy.hujson", "noise.key", "derp.key", "manifest.json", "db.sqlite", "backup.json", "RECOVERY.txt")


def _directory(server_id: str, workspace: str | None) -> Path:
    return Path(_path(workspace, "headscale-backups")) / server_id


def list_backups(server_id: str, *, workspace: str | None = None) -> list[Path]:
    """Complete backups of one network, oldest first."""
    root = _directory(server_id, workspace)
    if not root.is_dir() or root.is_symlink():
        return []
    return sorted(path for path in root.iterdir()
                  if re.fullmatch(r"[0-9]{8}T[0-9]{6}Z", path.name) and path.is_dir() and not path.is_symlink())


def backup_time(path: Path) -> datetime:
    return datetime.strptime(path.name, STAMP).replace(tzinfo=timezone.utc)


def _request(binding: ManagementBinding, action: str, files: dict[str, str] | None = None) -> dict:
    return exchange(binding.ssh, "backup", {"endpoint": binding.endpoint, "action": action, "files": files}, timeout=300)


def _verify(files: dict[str, bytes], endpoint: str) -> dict:
    """Check that a snapshot is whole and belongs to this network; return its manifest."""
    if set(files) != set(FILES):
        raise ValueError("Incomplete Headscale backup")
    digests = parse_json(files["backup.json"]).get("sha256")
    if (not isinstance(digests, dict) or set(digests) != set(FILES) - {"backup.json", "RECOVERY.txt"}
            or any(hashlib.sha256(files[name]).hexdigest() != digest for name, digest in digests.items())):
        raise ValueError("Damaged Headscale backup")
    manifest = parse_json(files["manifest.json"])
    if not isinstance(manifest, dict) or manifest.get("endpoint") != endpoint:
        raise ValueError("This backup belongs to another Headscale server")
    return manifest


def back_up(reference: str, *, workspace: str | None = None) -> Path:
    """Copy the network here, then drop backups beyond the newest ten."""
    binding = resolve_management(reference, workspace=workspace)
    with resource_lock("headscale-management", normalize_workspace_dir(workspace)):
        devices = [node["id"] for node in _control(binding, "admin", {"action": "nodes_list", "parameters": {}})["nodes"]]
        snapshot = _request(binding, "backup")
        files = unpack(snapshot["files"])
        _verify(files, binding.endpoint)
        root = _directory(binding.server_id, workspace)
        for directory in (root.parent, root):
            check_directory_path(str(directory))
            directory.mkdir(mode=0o700, exist_ok=True)
            info = directory.stat()
            if info.st_uid != os.geteuid() or info.st_mode & 0o077:
                raise ValueError("Unsafe private backup directory")
        destination = root / datetime.now(timezone.utc).strftime(STAMP)
        with tempfile.TemporaryDirectory(prefix=".partial-", dir=root) as temporary:
            staging = Path(temporary) / "backup"
            staging.mkdir(mode=0o700)
            for name, content in files.items():
                write_bytes_atomic(str(staging / name), content)
            write_bytes_atomic(str(staging / DEVICES), json.dumps(devices).encode())
            write_bytes_atomic(str(staging / CERTIFICATES), json.dumps(snapshot.get("certificates", {})).encode())
            fsync_tree(str(staging))
            rename_path_durable(str(staging), str(destination))
        _request(binding, "confirm")
        for old in list_backups(binding.server_id, workspace=workspace)[:-KEEP]:
            shutil.rmtree(old)
        return destination


def read_backup(path: Path, endpoint: str) -> tuple[dict[str, bytes], dict]:
    """Read one private backup directory and return its files and manifest."""
    check_directory_path(str(path))
    files = {}
    for name in FILES:
        fd = os.open(path / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as source:
            info = os.fstat(source.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
                raise ValueError("Unsafe private backup file")
            files[name] = source.read()
    return files, _verify(files, endpoint)


def restore(reference: str, files: dict[str, bytes], *, workspace: str | None = None) -> str | None:
    """Send one snapshot to the server; return why it was refused, if it was."""
    binding = resolve_management(reference, workspace=workspace)
    _verify(files, binding.endpoint)
    with resource_lock("headscale-management", normalize_workspace_dir(workspace)):
        result = _request(binding, "restore", pack(files))
    return None if result.get("restored") is True else str(result.get("reason"))


def restore_certificates(reference: str, source: Path, *, workspace: str | None = None) -> int:
    """Let a restored server renew its machines' certificates; return how many."""
    try:
        requests = parse_json((source / CERTIFICATES).read_bytes())
    except (OSError, ValueError):
        return 0  # Backups from earlier versions have none.
    if not isinstance(requests, dict) or not requests:
        return 0
    return _request(resolve_management(reference, workspace=workspace), "certificates", requests)["registered"]


def saved_devices(path: Path) -> list[str]:
    """IDs of the devices that a backup holds; none when its list is unreadable."""
    try:
        saved = parse_json((path / DEVICES).read_bytes())
    except (OSError, ValueError):
        return []
    return saved if isinstance(saved, list) else []


def default_backup(server_id: str, *, workspace: str | None = None) -> Path | None:
    """The newest backup that holds devices, else the newest.

    A server that was set up again can have been backed up while still empty.
    """
    backups = list_backups(server_id, workspace=workspace)
    return next((path for path in reversed(backups) if saved_devices(path)), backups[-1] if backups else None)


def restore_hint(server_id: str, name: str, device_ids: list[str], *, workspace: str | None = None) -> str | None:
    """Point an empty server at its saved network."""
    saved = default_backup(server_id, workspace=workspace)
    if device_ids or saved is None or not saved_devices(saved):
        return None
    return (f"No system is enrolled on this server, but the backup of {backup_time(saved):%Y-%m-%d} holds "
            f"{len(saved_devices(saved))}. Bring them back: basaltw headscale-manage restore {shlex.quote(name)}")


def unsaved_devices(server_id: str, device_ids: list[str], *, workspace: str | None = None) -> int | None:
    """Count enrolled devices that the newest backup lacks; None without a backup."""
    backups = list_backups(server_id, workspace=workspace)
    return len(set(device_ids) - set(saved_devices(backups[-1]))) if backups else None


def backup_is_current(server_id: str, device_ids: list[str], *, workspace: str | None = None) -> bool:
    """Whether the newest backup is recent and holds every enrolled device.

    A server that was set up again numbers its devices from 1, so callers must
    also know that this server was backed up.
    """
    return (unsaved_devices(server_id, device_ids, workspace=workspace) == 0
            and datetime.now(timezone.utc) - backup_time(list_backups(server_id, workspace=workspace)[-1]) < MAX_AGE)

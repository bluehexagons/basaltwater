"""Resolve and open the two versions of a reviewed finding for the local panel."""

from __future__ import annotations

from contextlib import ExitStack, contextmanager
from itertools import islice
import json
import os
from pathlib import Path
import stat

from lib.data_actions import finding_revision, validate_data_action
from lib.data_preview import COMPARE_FIELDS, SAMPLE_BYTES, identity, observe
from lib.machine_state import load_setup_config
from lib.runtime_config import RuntimeConfig
from lib.task_utils import validate_sync_paths
from sync.service_tools.scrub_findings import METADATA_DIR, QUARANTINE_DIR
from sync.service_tools.scrub_manage import require_scrub_mounts
from sync.service_tools.storage_ops import get_sync_op_id, load_last_run, resolve_scrub_database_path

REPORT_LIMIT = 64 * 1024 * 1024


def _open_regular(path: Path, stack: ExitStack) -> int:
    """Pin every component and check the inode type before opening it for reading."""
    flags = os.O_PATH | os.O_NOFOLLOW
    with ExitStack() as parent:
        descriptor = os.open("/", flags | os.O_DIRECTORY)
        parent.callback(os.close, descriptor)
        for component in path.parts[1:-1]:
            descriptor = os.open(component, flags | os.O_DIRECTORY, dir_fd=descriptor)
            parent.callback(os.close, descriptor)
        pinned = os.open(path.name, flags, dir_fd=descriptor)
        parent.callback(os.close, pinned)
        info = os.fstat(pinned)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("The version is not a singly linked regular file")
        readable = os.open(f"/proc/self/fd/{pinned}", os.O_RDONLY | os.O_NONBLOCK)
        stack.callback(os.close, readable)
        return readable


def _entry(database: Path, directory: str, relative: str, revision: str) -> dict:
    with ExitStack() as stack:
        descriptor = _open_regular(database / METADATA_DIR / "findings.json", stack)
        info = os.fstat(descriptor)
        if info.st_uid != os.geteuid() or info.st_mode & 0o022 or info.st_size > REPORT_LIMIT:
            raise ValueError("The finding report could not be verified")
        with os.fdopen(os.dup(descriptor), "rb") as stream:
            raw = stream.read(REPORT_LIMIT + 1)
        if len(raw) > REPORT_LIMIT or identity(os.fstat(descriptor)) != identity(info):
            raise ValueError("The finding report changed. Reload the findings and compare again.")
    report = json.loads(raw)
    if not isinstance(report, dict) or report.get("version") != 1 or report.get("directory") != directory:
        raise ValueError("The finding report could not be verified")
    entry = report.get("files", {}).get(relative, {}) if isinstance(report.get("files"), dict) else {}
    if not isinstance(entry, dict) or entry.get("state") != "open" or finding_revision(entry) != revision:
        raise ValueError("The finding changed. Reload the findings and compare again.")
    return entry


def _alternates(file: Path, config: RuntimeConfig):
    """Mirror roots use rsync's contents-relative layout in either direction."""
    for source, destination, interval in config.all_sync_specs():
        try:
            validate_sync_paths(source, destination, resolve=False)
        except ValueError:
            continue
        source_root, destination_root = Path(os.path.normpath(source)), Path(os.path.normpath(destination))
        if Path("/") in {source_root, destination_root}:
            continue
        if file.is_relative_to(source_root) and file != source_root:
            yield "Mirror copy", destination_root / file.relative_to(source_root), source, destination, interval
        elif file.is_relative_to(destination_root) and file != destination_root:
            yield "Sync source", source_root / file.relative_to(destination_root), source, destination, interval


def _allowed(path: Path, parity: set[Path]) -> bool:
    return not {METADATA_DIR, QUARANTINE_DIR}.intersection(path.parts) and not any(path.is_relative_to(root) for root in parity)


def _version(path: Path, label: str, stack: ExitStack) -> tuple[dict, int | None, tuple[bytes, bytes] | None]:
    version = {"path": str(path), "label": label}
    try:
        descriptor = _open_regular(path, stack)
        before = identity(os.fstat(descriptor))
        size = before[2]
        version.update(size=size, mtime_ns=before[3])
        try:
            details = observe(descriptor, str(path), size)
            start = os.pread(descriptor, SAMPLE_BYTES, 0)
            end = os.pread(descriptor, SAMPLE_BYTES, max(SAMPLE_BYTES, size - SAMPLE_BYTES))
        except OSError:
            return {**version, "note": "Storage did not return a readable sample of this file."}, None, None
        if identity(os.fstat(descriptor)) != before:
            return {"path": str(path), "label": label, "note": "This version changed while being read. Compare again."}, None, None
        version.update(details)
        if "mime" in version:
            version["identity"] = before
        return version, descriptor if "mime" in version else None, (start, end)
    except FileNotFoundError:
        return {**version, "note": "This file is missing."}, None, None
    except (OSError, ValueError):
        return {**version, "note": "This version could not be read as a regular file."}, None, None


@contextmanager
def compare(parameters: dict):
    if not isinstance(parameters, dict) or parameters.keys() != COMPARE_FIELDS:
        raise ValueError("Invalid comparison request")
    fields = validate_data_action({**parameters, "action": "verify", "backup": "", "job_id": "0" * 32})
    config = RuntimeConfig.from_dict(load_setup_config() or {})
    pairs = {(os.path.normpath(root), resolve_scrub_database_path(root, db)) for root, db, _, _ in config.scrub_specs}
    directory, database, path = (fields[name] for name in ("directory", "database", "file"))
    if (directory, database) not in pairs:
        raise ValueError("This scrub task is no longer configured")
    parity = {Path(db) for _, db in pairs}
    file = Path(path)
    if not _allowed(file, parity):
        raise ValueError("The selected path is reserved for storage management")
    require_scrub_mounts([database], config, "scrub comparison")
    entry = _entry(Path(database), directory, str(file.relative_to(directory)), fields["finding"])
    with ExitStack() as stack:
        try:
            require_scrub_mounts([directory, path], config, "scrub comparison")
        except (OSError, ValueError):
            current = {"path": path, "label": "Current file", "note": "The source mount is unavailable."}
            current_fd = current_sample = None
        else:
            current, current_fd, current_sample = _version(file, "Current file", stack)
        reviewed = entry.get("file_identity")
        if isinstance(reviewed, list) and len(reviewed) == 5 and all(type(value) is int for value in reviewed):
            current["checked_size"] = reviewed[2]
            current["checked_mtime_ns"] = reviewed[3]
        alternate = {"label": "Alternate version", "note": "No readable file was found in configured sync or backup locations."}
        alternate_fd, alternate_sample = None, None
        # Remain bounded even if many backups protect the same file.
        for label, candidate, source, destination, interval in islice(_alternates(file, config), 8):
            if not _allowed(candidate, parity):
                continue
            try:
                require_scrub_mounts([str(candidate)], config, "scrub comparison")
            except (OSError, ValueError):
                continue
            alternate, alternate_fd, alternate_sample = _version(candidate, label, stack)
            if alternate_sample is not None:
                alternate["can_restore"] = True
                alternate["sync_interval"] = interval
                try:
                    last = load_last_run().get(get_sync_op_id(source, destination))
                except (OSError, ValueError, RuntimeError):
                    last = None
                if last is not None and 0 <= last < 253402300800:
                    alternate["last_sync_ns"] = int(last * 1_000_000_000)
                break
        observation = ""
        if current_sample is not None and alternate_sample is not None:
            if current["size"] != alternate["size"]:
                observation = "The versions have different sizes."
            elif current_sample != alternate_sample:
                observation = "The versions differ in the bytes sampled."
            elif current["size"] <= SAMPLE_BYTES * 2:
                observation = "The versions contain the same bytes."
            else:
                observation = "The first and last 4 KiB match. The rest of each file was not compared."
        yield {"versions": [current, alternate], "observation": observation}, [fd for fd in (current_fd, alternate_fd) if fd is not None]

"""Resolve and open the two versions of a reviewed finding for the local panel."""

from __future__ import annotations

from contextlib import ExitStack, contextmanager
from hashlib import sha256
from itertools import islice
import json
import os
from pathlib import Path
import stat

from lib.data_actions import finding_revision, validate_data_action
from lib.data_preview import (
    ALTERNATE_FIELD, COMPARE_FIELDS, SAMPLE_BYTES, identity, observe, read_sample, valid_comparison_fields,
)
from lib.machine_state import load_setup_config
from lib.runtime_config import RuntimeConfig
from lib.task_utils import parse_backup_options, validate_sync_paths
from sync.service_tools.scrub_findings import METADATA_DIR, QUARANTINE_DIR
from sync.service_tools.scrub_manage import require_scrub_mounts
from sync.service_tools.storage_ops import get_sync_op_id, load_last_run, resolve_scrub_database_path

REPORT_LIMIT = 64 * 1024 * 1024
ALTERNATE_LIMIT = 8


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


def _alternates(file: Path, config: RuntimeConfig, parity: set[Path]):
    """Mirror roots use rsync's contents-relative layout in either direction."""
    seen = {file}
    for source, destination, interval, *options in config.all_sync_specs():
        try:
            # Restore points hold hard links, which comparisons do not open.
            if parse_backup_options(options).keep:
                continue
            validate_sync_paths(source, destination, resolve=False)
        except ValueError:
            continue
        source_root, destination_root = Path(os.path.normpath(source)), Path(os.path.normpath(destination))
        if Path("/") in {source_root, destination_root}:
            continue
        if file.is_relative_to(source_root) and file != source_root:
            label, candidate = "Mirror copy", destination_root / file.relative_to(source_root)
        elif file.is_relative_to(destination_root) and file != destination_root:
            label, candidate = "Sync source", source_root / file.relative_to(destination_root)
        else:
            continue
        if candidate in seen or not _allowed(candidate, parity):
            continue
        seen.add(candidate)
        yield sha256(os.fsencode(candidate)).hexdigest(), label, candidate, source, destination, interval


def _allowed(path: Path, parity: set[Path]) -> bool:
    return not {METADATA_DIR, QUARANTINE_DIR}.intersection(path.parts) and not any(path.is_relative_to(root) for root in parity)


def _version(
    path: Path, label: str, stack: ExitStack, *, current_identity: list[int] | None = None,
) -> tuple[dict, int | None, tuple[bytes, bytes] | None]:
    version = {"path": str(path), "label": label}
    try:
        descriptor = _open_regular(path, stack)
        before = identity(os.fstat(descriptor))
        size = before[2]
        version.update(size=size, mtime_ns=before[3])
        if current_identity and before[:2] == current_identity[:2]:
            return {**version, "note": "This location points to the current file."}, None, None
        try:
            details = observe(descriptor, str(path), size)
            end_offset = max(SAMPLE_BYTES, size - SAMPLE_BYTES)
            start = read_sample(descriptor, min(size, SAMPLE_BYTES))
            end = read_sample(descriptor, max(0, size - end_offset), end_offset)
        except OSError:
            return {**version, "note": "Storage did not return a readable sample of this file."}, None, None
        if identity(os.fstat(descriptor)) != before:
            return {"path": str(path), "label": label, "note": "This version changed while being read. Compare again."}, None, None
        version.update(details)
        version["identity"] = before
        return version, descriptor if "mime" in version else None, (start, end)
    except FileNotFoundError:
        return {**version, "note": "This file is missing.", "identity": None}, None, None
    except (OSError, ValueError):
        return {**version, "note": "This version could not be read as a regular file."}, None, None


def _restore_notice(entry: dict, current: dict) -> str:
    if entry.get("category") in {"missing_parity", "invalid_parity"}:
        return "Restoring a copy requires usable parity. If you recover the parity set, verify this finding again."
    if "file_identity" not in entry:
        return "Verify this finding to record the current file identity before restoring a copy."
    if "identity" not in current:
        return "The current file could not be checked for changes. Check its storage and verify the finding before restoring a copy."
    if current["identity"] != entry["file_identity"]:
        return "The current file changed since the last check. Verify the finding again before restoring a copy."
    return ""


@contextmanager
def compare(parameters: dict):
    if not isinstance(parameters, dict) or not valid_comparison_fields(parameters):
        raise ValueError("Invalid comparison request")
    fields = validate_data_action({key: parameters[key] for key in COMPARE_FIELDS}
                                  | {"action": "verify", "backup": "", "job_id": "0" * 32})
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
        restore_notice = _restore_notice(entry, current)
        alternate = {"label": "Alternate version", "note": "No readable file was found in configured sync or backup locations."}
        alternate_fd, alternate_sample = None, None
        choices = list(islice(_alternates(file, config, parity), ALTERNATE_LIMIT))
        requested = parameters.get(ALTERNATE_FIELD)
        selected = ""
        for key, label, candidate, source, destination, interval in choices:
            if requested and key != requested:
                continue
            try:
                require_scrub_mounts([str(candidate)], config, "scrub comparison")
            except (OSError, ValueError):
                version = {"path": str(candidate), "label": label, "note": "This copy’s mount is unavailable."}
                descriptor = sample = None
            else:
                version, descriptor, sample = _version(candidate, label, stack, current_identity=current.get("identity"))
            if not selected or sample is not None:
                selected, alternate, alternate_fd, alternate_sample = key, version, descriptor, sample
                selected_sync = source, destination, interval
            if sample is not None:
                break
        if selected:
            source, destination, interval = selected_sync
            alternate["sync_interval"] = interval
            try:
                last = load_last_run().get(get_sync_op_id(source, destination))
            except (OSError, ValueError, RuntimeError):
                last = None
            if last is not None and 0 <= last < 253402300800:
                alternate["last_sync_ns"] = int(last * 1_000_000_000)
        elif requested:
            alternate["note"] = "That copy is no longer available in this task’s configured locations."
        if alternate_sample is not None and not restore_notice:
            try:
                validate_data_action({**fields, "action": "restore", "backup": alternate["path"]})
            except ValueError:
                restore_notice = "This copy’s path cannot be used for a panel restore."
            else:
                alternate["can_restore"] = True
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
        for version in (current, alternate):
            if "mime" not in version:
                version.pop("identity", None)
        yield {"versions": [current, alternate], "observation": observation, "restore_notice": restore_notice,
               "alternates": [{"key": key, "label": label, "path": str(candidate)} for key, label, candidate, *_ in choices],
               "selected_alternate": selected}, [fd for fd in (current_fd, alternate_fd) if fd is not None]

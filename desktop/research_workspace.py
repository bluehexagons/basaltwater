"""Explicit research selections and host-local bindings for offline run records."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re

from desktop.qa_artifacts import new_bundle
from desktop.record_bundles import _read
from lib.atomic_io import parse_json, write_bytes_atomic, write_json_atomic
from lib.validation import validate_filesystem_path

_FILE_LIMIT = 1024 * 1024


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def _fingerprint(value):
    return _digest(json.dumps(value, separators=(",", ":"), sort_keys=True).encode())


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}", value):
        raise ValueError("Expected a short workspace, subject or finding ID")
    return value


def _relative(name):
    if not isinstance(name, str) or not 1 <= len(name) <= 512:
        raise ValueError("Expected a relative research document name")
    validate_filesystem_path(name)
    path = Path(name)
    if (name != str(path) or path.is_absolute() or "\\" in name or set(path.parts) & {"..", ".git"}
            or path.suffix.lower() not in (".md", ".txt")):
        raise ValueError("Select canonical relative Markdown or text files inside the workspace")
    return path


def _entry(source, subject):
    path = Path(source).absolute()
    data = parse_json(_read(path, 65536))
    if (not isinstance(data, dict) or set(data) != {"schema_version", "workspace_id", "subjects"}
            or type(data["schema_version"]) is not int or data["schema_version"] != 1
            or not isinstance(data["subjects"], dict) or not 1 <= len(data["subjects"]) <= 128):
        raise ValueError("Expected a version 1 research map with 1–128 subjects")
    workspace_id = identifier(data["workspace_id"])
    entry = data["subjects"].get(identifier(subject))
    if (not isinstance(entry, dict) or set(entry) - {"brief", "references"}
            or not isinstance(entry.get("references", []), list) or len(entry.get("references", [])) > 15):
        raise ValueError("Select a subject with a brief and up to 15 references")
    return workspace_id, entry


def _selection(source, subject):
    workspace_id, entry = _entry(source, subject)
    files, contents = [], []
    seen = set()
    for number, name in enumerate([entry.get("brief"), *entry.get("references", [])]):
        relative = _relative(name)
        if name in seen:
            raise ValueError("Duplicate research document")
        seen.add(name)
        raw = _read(Path(source).absolute().parent / relative, _FILE_LIMIT)
        if b"\0" in raw or not raw.decode().strip():
            raise ValueError("Expected nonempty UTF-8 research documents")
        files.append({"path": name, "artifact": _snapshot_name(number), "sha256": _digest(raw), "bytes": len(raw)})
        contents.append(raw)
    selected = {"workspace_id": workspace_id, "subject": subject, "files": files}
    return {**selected, "selection_sha256": _fingerprint(selected)}, contents


def _snapshot_name(index):
    return f"reference-{index:02}.md" if index else "brief.md"


def _binding(source, store, workspace_id, *, create=False):
    root = Path(source).absolute().parent
    validate_filesystem_path(store)
    folder = Path(store).absolute()
    if (folder != folder.resolve() or folder.is_relative_to(root) or root.is_relative_to(folder)
            or any((parent / ".git").exists() for parent in (folder, *folder.parents))):
        raise ValueError("Select a separate canonical private store outside the workspace and Git")
    if create:
        folder = new_bundle(store)
    info = folder.stat()
    if not folder.is_dir() or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("Expected a private store owned by the current account")
    # Store location and directory identities locally. A copied folder is a new binding.
    marker = {"schema_version": 1, "kind": "research-store", "workspace_id": workspace_id,
              "binding_sha256": _fingerprint([str(root), root.stat().st_ino, str(folder), info.st_ino])}
    target = folder / "workspace.json"
    if create:
        write_json_atomic(str(target), marker)
    else:
        saved = parse_json(_read(target, 4096, private=True))
        if saved != marker or type(saved["schema_version"]) is not int:
            raise ValueError("Store does not match this workspace and location")
    return folder


def _destination(folder, subject, run_id, attempt_id):
    return folder / ("attempt-" + _fingerprint([subject, run_id, attempt_id]))


def inspect(source, subject, *, store=None, bind_store=None, run_id=None, attempt_id=None):
    """Read only explicitly selected documents. Only --bind-store writes anything."""
    if store is not None and bind_store is not None:
        raise ValueError("Choose an existing store or create a fresh binding")
    if (run_id is None) != (attempt_id is None) or (run_id is not None and store is None):
        raise ValueError("Attempt lookup requires --store, --run-id and --attempt-id together")
    if run_id is None:
        pin, _ = _selection(source, subject)
    else:
        # Old runs remain locatable when a selected working document is missing.
        workspace_id, _ = _entry(source, subject)
        pin = {"workspace_id": workspace_id, "subject": subject}
    result = {**pin, "input_authority": False, "store_state": "unselected"}
    if store is not None or bind_store is not None:
        folder = _binding(source, store if store is not None else bind_store,
                          pin["workspace_id"], create=bind_store is not None)
        result["store_state"] = "bound" if bind_store is not None else "verified"
        if run_id is not None:
            directory = _destination(folder, subject, run_id, attempt_id)
            ledger = directory / "run.json"
            if directory.is_symlink() or ledger.is_symlink():
                raise ValueError("Unexpected link in stored attempt")
            if directory.exists():
                result["attempt_state"] = "present" if ledger.is_file() else "incomplete"
                result["attempt_directory"] = str(directory)
            else:
                result["attempt_state"] = "absent"
    return result


def prepare(source, subject, expected, store, run_id, attempt_id):
    pin, contents = _selection(source, subject)
    if pin["selection_sha256"] != expected:
        raise ValueError("Research selection changed. Review the chosen files and digests again")
    folder = _binding(source, store, pin["workspace_id"])
    destination = _destination(folder, subject, run_id, attempt_id)
    if destination.exists() or destination.is_symlink():
        raise ValueError("Attempt already exists. Inspect the original ledger before continuing")
    return str(destination), pin, contents


def save(directory, pin, contents):
    for row, content in zip(pin["files"], contents, strict=True):
        write_bytes_atomic(str(directory / row["artifact"]), content)


def validate(pin, brief):
    if (not isinstance(pin, dict) or set(pin) != {"workspace_id", "subject", "files", "selection_sha256"}
            or not isinstance(pin["files"], list) or not 1 <= len(pin["files"]) <= 16):
        raise ValueError("Invalid research selection")
    identifier(pin["workspace_id"])
    identifier(pin["subject"])
    if _fingerprint({key: pin[key] for key in ("workspace_id", "subject", "files")}) != pin["selection_sha256"]:
        raise ValueError("Invalid research selection digest")
    names = set()
    for index, row in enumerate(pin["files"]):
        if (not isinstance(row, dict) or set(row) != {"path", "artifact", "bytes", "sha256"}
                or row["artifact"] != _snapshot_name(index) or type(row["bytes"]) is not int
                or not 0 < row["bytes"] <= _FILE_LIMIT or not isinstance(row["sha256"], str)
                or not re.fullmatch("[a-f0-9]{64}", row["sha256"])
                or _relative(row["path"]) in names):
            raise ValueError("Invalid research snapshot")
        names.add(Path(row["path"]))
        if index == 0 and {key: row[key] for key in ("artifact", "sha256", "bytes")} != brief:
            raise ValueError("Research selection disagrees with saved brief")


def status(directory, pin):
    """Verify numbered private siblings without following any path from the ledger."""
    rows = []
    for index, row in enumerate(pin["files"]):
        try:
            raw = _read(directory / _snapshot_name(index), _FILE_LIMIT, private=True)
        except (ValueError, OSError, RuntimeError):
            state = "unavailable"
        else:
            state = "verified" if len(raw) == row["bytes"] and _digest(raw) == row["sha256"] else "mismatched"
        rows.append({**row, "state": state})
    return {**pin, "files": rows, "verified": all(row["state"] == "verified" for row in rows)}

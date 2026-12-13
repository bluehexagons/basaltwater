"""Offline review of mapped GitHub release files, without extracting project code."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re
import stat
import zipfile

from lib.atomic_io import read_regular_file
from lib.publishing_artifacts import MAX_BYTES, MAX_FILES
from lib.publishing_github import MAX_ARCHIVE_BYTES, read_release_tar, release_zip_entries
from lib.setup_directories import directory_fd
from lib.validation import validate_filesystem_path


def _checksums(parent: int, name: str) -> dict[str, str]:
    validate_filesystem_path(name)
    if Path(name).name != name or name in ("", "..") or "\\" in name:
        raise ValueError("--checksums needs a filename inside --assets-dir.")
    raw = read_regular_file(name, dir_fd=parent, max_bytes=1024 * 1024, label="Checksum list")
    result = {}
    for index, line in enumerate(raw.decode("utf-8").splitlines(), 1):
        if not line.strip():
            continue
        match = re.fullmatch(r"([a-fA-F0-9]{64}) [ *]([^/\\\x00-\x1f]+)", line)
        if not match or match[2] in (".", "..") or match[2] in result:
            raise ValueError(f"Invalid or duplicate SHA-256 entry on line {index}. Use sha256sum with plain filenames.")
        result[match[2]] = match[1].lower()
    return result


def _layout(stream, name: str) -> dict:
    if name.lower().endswith(".zip"):
        with release_zip_entries(stream) as (_, entries, _, total):
            paths = {path for _, path in entries}
            files = {path for item, path in entries if not item.is_dir()}
    else:
        paths, files, total = read_release_tar(stream)
    if not files:
        raise ValueError("archive contains no files")
    for path in paths:
        parent = path.rpartition("/")[0]
        while parent:
            if parent in files:
                raise ValueError("a file is also used as a directory")
            parent = parent.rpartition("/")[0]
    roots = {path.partition("/")[0] for path in paths}
    wrapper = next(iter(roots)) if len(roots) == 1 and not roots.intersection(files) else ""
    return {"file_count": len(files), "unpacked_bytes": total, "wrapped": bool(wrapper),
            "root_index": "index.html" in files, "wrapped_index": f"{wrapper}/index.html" in files}


def _inspect(parent: int, name: str, checksums: dict | None) -> dict:
    info = os.stat(name, dir_fd=parent, follow_symlinks=False)
    if not stat.S_ISREG(info.st_mode):
        return {"status": "not a regular file"}
    if not info.st_size:
        return {"status": "empty"}
    if info.st_size > MAX_ARCHIVE_BYTES:
        return {"status": "exceeds the GitHub import size limit"}
    result = {"size_bytes": info.st_size, "status": "present"}
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    with os.fdopen(fd, "rb") as stream:
        if not os.path.samestat(info, os.fstat(fd)):
            return {"status": "file changed during inspection"}
        if checksums is not None:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
            result.update(sha256=digest, checksum_verified=checksums.get(name) == digest)
            if name not in checksums:
                return {**result, "status": "missing SHA-256 entry"}
            if not result["checksum_verified"]:
                return {**result, "status": "SHA-256 mismatch"}
            stream.seek(0)
        try:
            result.update(_layout(stream, name))
        except (zipfile.BadZipFile, NotImplementedError, ValueError) as exc:
            kind = "ZIP" if name.lower().endswith(".zip") else "tar.gz"
            return {**result, "status": f"invalid {kind}: {exc}"}
        current = os.stat(name, dir_fd=parent, follow_symlinks=False)
        if (not os.path.samestat(info, current) or info.st_size != current.st_size
                or info.st_ctime_ns != current.st_ctime_ns or info.st_mtime_ns != current.st_mtime_ns):
            return {"status": "file changed during inspection"}
    return result


def _status(row: dict, layout: dict) -> str:
    if layout["status"] != "present":
        return layout["status"]
    if row["unwrap"] and not layout["wrapped"]:
        return "unwrap requires a single outer directory"
    if row["browser"] and not layout["wrapped_index" if row["unwrap"] else "root_index"]:
        if layout["wrapped_index"]:
            return 'index.html is nested. Set "unwrap": true or package the folder contents'
        return "browser build needs lowercase index.html at the prepared root"
    return "present"


def inspect_assets(root: Path, assets_dir: str, checksums: str | None, rows: list[dict], issues: list[str]) -> None:
    """Inspect each file once, then check its layout against each destination."""
    files = {}
    depots = {}
    with directory_fd(str(root / assets_dir)) as parent:
        expected = _checksums(parent, checksums) if checksums is not None else None
        for row in rows:
            name = row["archive"]
            if name not in files:
                try:
                    files[name] = _inspect(parent, name, expected)
                except FileNotFoundError:
                    files[name] = {"status": "missing"}
            layout = files[name]
            row.update({k: v for k, v in layout.items() if k not in ("root_index", "wrapped_index")})
            state = row["status"] = _status(row, layout)
            if state != "present":
                message = f"{assets_dir}/{name}: {state}"
                if message not in issues:
                    issues.append(message)
            elif row["provider"] == "steam":
                depots.setdefault(row["app"], {})[row["depot"]] = layout
    for app, archives in depots.items():
        if (sum(a["file_count"] for a in archives.values()) > MAX_FILES
                or sum(a["unpacked_bytes"] for a in archives.values()) > MAX_BYTES):
            issues.append(f"Steam App {app} exceeds the combined depot file or size limit.")

"""Read-only review of mapped GitHub release files, without extracting project code."""

from __future__ import annotations

from functools import partial
import hashlib
import os
from pathlib import Path
import re
import stat
import tempfile
import zipfile
import zlib

from lib.atomic_io import read_regular_file
from lib.publishing.artifacts import MAX_BYTES, MAX_FILES
from lib.publishing.github import (MAX_ARCHIVE_BYTES, published_release_archives, read_release_tar,
                                   redownload_release, release_zip_entries)
from lib.publishing.html5 import INDEX_LIMIT, browser_issues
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


def _layout(stream, name: str, browser: bool) -> dict:
    sizes = {}
    index = None

    def inspect_file(path, size, open_member):
        nonlocal index
        sizes[path] = size
        # In a stream a root index can appear after a nested example.
        if path == "index.html" or (index is None and path.count("/") == 1 and path.endswith("/index.html")):
            with open_member() as source:
                index = source.read(INDEX_LIMIT + 1)

    if name.lower().endswith(".zip"):
        with release_zip_entries(stream) as (archive, entries, _, total):
            paths = {path for _, path in entries}
            files = {path for item, path in entries if not item.is_dir()}
            if browser:
                for item, path in entries:
                    if not item.is_dir():
                        inspect_file(path, item.file_size, partial(archive.open, item))
    else:
        paths, files, total = read_release_tar(stream, inspect_file=inspect_file if browser else None)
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
    problems = []
    if browser and index is not None:
        if wrapper:
            sizes = {path[len(wrapper) + 1:]: size for path, size in sizes.items()}
        problems = browser_issues(sizes, index[:INDEX_LIMIT])
    return {"browser_issues": problems, "index_truncated": index is not None and len(index) > INDEX_LIMIT,
            "file_count": len(files), "unpacked_bytes": total, "wrapped": bool(wrapper),
            "root_index": "index.html" in files, "wrapped_index": f"{wrapper}/index.html" in files}


def _inspect(parent: int, name: str, checksums: dict | None, browser: bool) -> dict:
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
            result.update(_layout(stream, name, browser))
        except (zipfile.BadZipFile, zlib.error, EOFError, NotImplementedError, ValueError) as exc:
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
    if row["browser"] and layout["browser_issues"]:
        return "itch.io HTML5: " + "; ".join(layout["browser_issues"])
    return "present"


def inspect_assets(root: Path, assets_dir: str, checksums: str | None, rows: list[dict], issues: list[str]) -> None:
    """Inspect each file once, then check its layout against each destination."""
    with directory_fd(str(root / assets_dir)) as parent:
        expected = _checksums(parent, checksums) if checksums is not None else None

        def local(name, browser):
            try:
                return _inspect(parent, name, expected, browser)
            except FileNotFoundError:
                return {"status": "missing"}

        _review(rows, issues, assets_dir, local)


def inspect_release(root: Path, tag: str, rows: list[dict], issues: list[str]) -> str:
    from lib.github_maintenance import _git_remote_url, _parse_github_remote

    repository = _parse_github_remote(_git_remote_url(str(root)))
    if not repository:
        raise ValueError("--release needs a GitHub origin in the selected checkout.")
    home = Path.home()
    _, _, sources = next(published_release_archives(home, repository, private=False, tag=tag))

    def remote(name, browser):
        source = sources.get(name)
        if not source:
            return {"status": "missing or ineligible GitHub asset (requires one uploaded archive with SHA-256)"}
        with tempfile.TemporaryDirectory(prefix="basaltwater-release-") as temporary:
            redownload_release(home, source, Path(temporary) / name, private=False)
            with directory_fd(temporary) as parent:
                return {**_inspect(parent, name, None, browser), "sha256": source["sha256"],
                        "asset_id": source["asset_id"], "checksum_verified": True}

    _review(rows, issues, f"{repository}@{tag}", remote)
    return repository


def _review(rows, issues, label, inspect):
    files = {}
    depots = {}
    browser = {row["archive"] for row in rows if row["browser"]}
    for row in rows:
        name = row["archive"]
        if name not in files:
            files[name] = inspect(name, name in browser)
        layout = files[name]
        row.update({k: v for k, v in layout.items() if k not in (
            "root_index", "wrapped_index", "browser_issues", "index_truncated")})
        if row["browser"] and layout.get("index_truncated"):
            row["index_truncated"] = True
        state = row["status"] = _status(row, layout)
        if state != "present":
            message = f"{label}/{name}: {state}"
            if message not in issues:
                issues.append(message)
        elif row["provider"] == "steam":
            depots.setdefault(row["app"], {})[row["depot"]] = layout
    for app, archives in depots.items():
        if (sum(a["file_count"] for a in archives.values()) > MAX_FILES
                or sum(a["unpacked_bytes"] for a in archives.values()) > MAX_BYTES):
            issues.append(f"Steam App {app} exceeds the combined depot file or size limit.")

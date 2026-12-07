"""Completed ZIPs on read-only build shares and disposable local upload files."""

from __future__ import annotations

from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import shutil
import stat
from typing import BinaryIO
from zipfile import BadZipFile

from lib.atomic_io import read_json_file, write_json_atomic
from lib.publishing_artifacts import checked_directory
from lib.publishing_github import MAX_ARCHIVE_BYTES, ReleaseImportError, asset_name, extract_zip
from lib.publishing_store import private_directory
from lib.release_management import validate_release_sha256_digest, validate_release_tag


ARCHIVE_RECORD = "publishing-archive.json"


def archive_backed(artifact: dict) -> bool:
    return (artifact.get("source") or {}).get("kind") == "archive"


def _archive_name(name: str) -> str:
    name = asset_name(name)
    if ":" in name:
        raise ReleaseImportError("Use a ZIP filename without a colon.")
    return name


def _read_archive(root: str, name: str, copy: BinaryIO | None = None, *, expected_size: int | None = None) -> tuple[int, str]:
    root_fd = os.open(checked_directory(root), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fd = os.open(_archive_name(name), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=root_fd)
    finally:
        os.close(root_fd)
    with os.fdopen(fd, "rb") as archive:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or not 0 < before.st_size <= MAX_ARCHIVE_BYTES:
            raise ReleaseImportError("Use a regular ZIP file of at most 2 GiB on the build share.")
        if expected_size is not None and before.st_size != expected_size:
            raise ReleaseImportError("The shared ZIP no longer matches the recorded size or SHA-256.")
        sha = hashlib.sha256()
        size = 0
        while chunk := archive.read(1024 * 1024):
            size += len(chunk)
            if size > before.st_size:
                raise ReleaseImportError("The shared ZIP changed while it was being read.")
            sha.update(chunk)
            if copy is not None:
                copy.write(chunk)
        after = os.fstat(fd)
        if (size != before.st_size or before.st_mtime_ns != after.st_mtime_ns
                or before.st_ctime_ns != after.st_ctime_ns or before.st_size != after.st_size):
            raise ReleaseImportError("The shared ZIP changed while it was being read.")
        return size, sha.hexdigest()


def complete_archive(directory: str, name: str, build_id: str) -> dict:
    root = checked_directory(directory)
    build_id = validate_release_tag(build_id)
    size, sha = _read_archive(str(root), name)
    record = {"version": 1, "archive": name, "build_id": build_id, "size": size, "sha256": sha}
    write_json_atomic(str(root / ARCHIVE_RECORD), record, mode=0o600)
    return record


def load_archive(directory: str) -> tuple[str, dict]:
    root = checked_directory(directory)
    try:
        record = read_json_file(str(root / ARCHIVE_RECORD), max_bytes=4096)
        if (not isinstance(record, dict) or set(record) != {"version", "archive", "build_id", "size", "sha256"}
                or type(record["version"]) is not int or record["version"] != 1
                or type(record["size"]) is not int or not 0 < record["size"] <= MAX_ARCHIVE_BYTES
                or not isinstance(record["sha256"], str)):
            raise ValueError("Invalid shared ZIP record")
        name = _archive_name(record["archive"])
        build_id = validate_release_tag(record["build_id"])
        sha = validate_release_sha256_digest("sha256:" + record["sha256"])
    except FileNotFoundError:
        raise ReleaseImportError("No completed shared ZIP was found. Run publish archive-complete on the builder.") from None
    except ValueError:
        raise ReleaseImportError("The shared ZIP completion record is invalid. Recreate it on the builder.") from None
    return build_id, {"kind": "archive", "directory": directory, "archive": name, "size": record["size"], "sha256": sha}


def clear_workspace(workspace: Path) -> None:
    if workspace.exists() or workspace.is_symlink():
        shutil.rmtree(private_directory(workspace))


@contextmanager
def unpack_archive(source: dict, workspace: Path):
    """The caller holds the workspace's lease throughout use, including native upload."""
    clear_workspace(workspace)
    private_directory(workspace)
    try:
        archive = workspace / "build.zip"
        payload = private_directory(workspace / "payload")
        try:
            with archive.open("xb") as copy:
                _, sha = _read_archive(source["directory"], source["archive"], copy, expected_size=source["size"])
            if sha != source["sha256"]:
                raise ReleaseImportError("The shared ZIP no longer matches the recorded size or SHA-256.")
            extract_zip(archive, payload)
        except FileNotFoundError:
            raise ReleaseImportError("The recorded ZIP is missing. Check the build share and restore that version.") from None
        except (BadZipFile, EOFError, NotImplementedError):
            raise ReleaseImportError("The shared ZIP could not be unpacked. Check the ZIP on the builder.") from None
        archive.unlink()
        yield payload
    finally:
        shutil.rmtree(workspace)

"""Completed ZIPs, storage-side handoffs, and disposable local upload files."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import ExitStack, contextmanager, suppress
import fcntl
import grp
import hashlib
import os
from pathlib import Path
import shutil
import stat
from typing import BinaryIO
from zipfile import BadZipFile

from lib.atomic_io import read_json_file, write_json_atomic
from lib.publishing.artifacts import MAX_BYTES, MAX_FILES, checked_directory, scan
from lib.publishing.github import MAX_ARCHIVE_BYTES, ReleaseImportError, asset_name, extract_release_archive, extract_zip
from lib.publishing.store import digest, private_directory
from lib.release_management import validate_release_sha256_digest, validate_release_tag
from lib.setup_directories import directory_fd
from lib.validation import validate_filesystem_path, validate_no_control_characters


ARCHIVE_RECORD = "publishing-archive.json"
_TRANSFER_PART = ".publishing-transfer.part"


class ArchivePending(ReleaseImportError):
    """A configured build stream has yet to receive a completed submission."""


def archive_backed(artifact: dict) -> bool:
    return bool(artifact.get("archive_storage") or artifact.get("depot_archives")) or (artifact.get("source") or {}).get("kind") == "archive"


def retained_archives(artifact: dict) -> list[dict]:
    if storage := artifact.get("archive_storage"):
        return [storage]
    return list(artifact.get("depot_archives", {}).values())


@contextmanager
def stage_archive(artifact: dict, workdir: Path):
    if artifact.get("depot_archives"):
        unpack = unpack_depots(artifact, workdir)
    elif storage := artifact.get("archive_storage"):
        unpack = unpack_retained_release(storage, artifact["source"], workdir)
    else:
        unpack = unpack_archive(artifact["source"], workdir)
    with unpack as payload:
        if digest(scan(payload)) != artifact["digest"]:
            raise ReleaseImportError("The unpacked archive does not match the prepared build.")
        yield payload


@contextmanager
def unpack_depots(artifact: dict, workspace: Path):
    clear_workspace(workspace)
    private_directory(workspace)
    try:
        payload = private_directory(workspace / "payload")
        totals = {depot: (0, 0) for depot in artifact["depot_archives"]}
        for entry in artifact["entries"]:
            depot = entry["path"].split("/", 1)[0]
            count, size = totals[depot]
            totals[depot] = count + 1, size + entry["size"]
        with ExitStack() as stack:
            for depot, storage in artifact["depot_archives"].items():
                source = artifact["source"]["depots"][depot]
                count, size = totals[depot]
                extracted = stack.enter_context(unpack_retained_release(
                    storage, source, workspace / ("archive-" + depot), max_files=count, max_bytes=size,
                ))
                extracted.rename(payload / depot)
            yield payload
    finally:
        shutil.rmtree(workspace)


def _archive_name(name: str) -> str:
    name = asset_name(name)
    if ":" in name:
        raise ReleaseImportError("Use a ZIP filename without a colon.")
    return name


def _read_archive(root_fd: int, name: str, copy: BinaryIO | None = None, *,
                  expected: dict | None = None, group: int = -1) -> tuple[int, str]:
    fd = os.open(_archive_name(name), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=root_fd)
    with os.fdopen(fd, "rb") as archive:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or not 0 < before.st_size <= MAX_ARCHIVE_BYTES:
            raise ReleaseImportError("Use a regular ZIP file of at most 2 GiB on the build share.")
        if expected is not None and before.st_size != expected["size"]:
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
        checksum = sha.hexdigest()
        if expected is not None and checksum != expected["sha256"]:
            raise ReleaseImportError("The shared ZIP no longer matches the recorded size or SHA-256.")
        if group != -1 and (before.st_gid != group or stat.S_IMODE(before.st_mode) != 0o640):
            os.fchown(fd, -1, group)
            os.fchmod(fd, 0o640)
            os.fsync(fd)
        return size, checksum


def complete_archive(directory: str, name: str, build_id: str) -> dict:
    root = checked_directory(directory)
    build_id = validate_release_tag(build_id)
    with directory_fd(str(root)) as root_fd:
        size, sha = _read_archive(root_fd, name)
        record = {"version": 1, "archive": name, "build_id": build_id, "size": size, "sha256": sha}
        _write_archive_record(root_fd, record)
    return record


def _write_archive_record(root_fd: int, record: dict, *, gid: int = -1) -> None:
    write_json_atomic(f"/proc/self/fd/{root_fd}/{ARCHIVE_RECORD}", record,
                      mode=0o600 if gid == -1 else 0o640, gid=gid)


def _load_archive_record(root_fd: int, *, optional: bool = False) -> dict | None:
    try:
        record = read_json_file(ARCHIVE_RECORD, max_bytes=4096, dir_fd=root_fd)
        if (not isinstance(record, dict) or set(record) != {"version", "archive", "build_id", "size", "sha256"}
                or type(record["version"]) is not int or record["version"] != 1
                or type(record["size"]) is not int or not 0 < record["size"] <= MAX_ARCHIVE_BYTES
                or not isinstance(record["sha256"], str)):
            raise ValueError("Invalid shared ZIP record")
        name = _archive_name(record["archive"])
        build_id = validate_release_tag(record["build_id"])
        sha = validate_release_sha256_digest("sha256:" + record["sha256"])
    except FileNotFoundError:
        if optional:
            return None
        raise ArchivePending("No completed shared ZIP was found. Check that the builder submitted the build and that the handoff finished.") from None
    except ValueError:
        raise ReleaseImportError("The shared ZIP completion record is invalid. Recreate it on the builder.") from None
    return {"version": 1, "archive": name, "build_id": build_id, "size": record["size"], "sha256": sha}


def archive_directory(value: str) -> str:
    """Validate configuration without accessing a network mount in a panel request."""
    validate_filesystem_path(value)
    path = Path(value).absolute()
    if ".." in path.parts:
        raise ValueError("Shared ZIP directory cannot contain '..'")
    return str(path)


def load_archive(directory: str) -> tuple[str, dict]:
    directory = archive_directory(directory)
    try:
        with directory_fd(directory) as root_fd:
            record = _load_archive_record(root_fd)
    except FileNotFoundError:
        raise ArchivePending("The shared ZIP directory is missing. Check the mount path or submit a completed build first.") from None
    return record["build_id"], {"kind": "archive", "directory": directory, "archive": record["archive"],
                                "size": record["size"], "sha256": record["sha256"]}


def _copy_archive(source_fd: int, target_fd: int, record: dict, *, gid: int, mode: int) -> None:
    from lib.builds.inputs import _rename_noreplace

    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW
    try:
        with os.fdopen(os.open(_TRANSFER_PART, flags, 0o600, dir_fd=target_fd), "wb") as copy:
            _read_archive(source_fd, record["archive"], copy, expected=record)
            copy.flush()
            if gid != -1:
                os.fchown(copy.fileno(), -1, gid)
            os.fchmod(copy.fileno(), mode)
            os.fsync(copy.fileno())
        _rename_noreplace(target_fd, _TRANSFER_PART, record["archive"])
    finally:
        with suppress(FileNotFoundError):
            os.unlink(_TRANSFER_PART, dir_fd=target_fd)


def _receive_archive(source_fd: int, target_fd: int, record: dict, *, gid: int) -> None:
    try:
        os.stat(record["archive"], dir_fd=target_fd, follow_symlinks=False)
    except FileNotFoundError:
        _copy_archive(source_fd, target_fd, record, gid=gid, mode=0o640 if gid != -1 else 0o600)
    else:
        _read_archive(source_fd, record["archive"], expected=record)
        try:
            _read_archive(target_fd, record["archive"], expected=record, group=gid)
        except ReleaseImportError as exc:
            raise ReleaseImportError("The destination already contains a different ZIP with this name. "
                                     "Use a new versioned filename.") from exc


@contextmanager
def _archive_destination(destination: str, gid: int, *, create: bool = True,
                         private: bool = False) -> Iterator[int]:
    mode = 0o700 if gid == -1 else 0o2750
    with directory_fd(str(Path(destination).absolute()), create=create, mode=mode,
                      exact_create_mode=True, gid=gid) as target_fd:
        fcntl.flock(target_fd, fcntl.LOCK_EX)
        target = os.fstat(target_fd)
        if target.st_uid != os.geteuid() or target.st_mode & 0o022:
            raise ReleaseImportError("The destination must be operator-owned and writable only by its owner.")
        if private and target.st_mode & 0o077:
            raise ReleaseImportError("Publishing inbox state must be accessible only to its owner.")
        if gid != -1 and (target.st_gid != gid or target.st_mode & 0o050 != 0o050):
            raise ReleaseImportError("Grant the requested group read and search access to the existing destination directory.")
        yield target_fd


def transfer_archive(source: str, destination: str, *, group: str = "") -> dict:
    """Copy a completed version to an operator-owned local directory on the storage host."""
    gid = -1
    if group:
        validate_no_control_characters(group, "Read group")
        try:
            gid = grp.getgrnam(group).gr_gid
        except KeyError:
            raise ReleaseImportError("The requested read group does not exist on this storage host.") from None

    validate_filesystem_path(destination)
    with directory_fd(str(checked_directory(source))) as source_fd:
        record = _load_archive_record(source_fd)
        with _archive_destination(destination, gid) as target_fd:
            if os.path.samestat(os.fstat(source_fd), os.fstat(target_fd)):
                raise ReleaseImportError("Select separate directories for the source and destination.")
            with suppress(FileNotFoundError):
                os.unlink(_TRANSFER_PART, dir_fd=target_fd)
            _receive_archive(source_fd, target_fd, record, gid=gid)
            # Make the ZIP's directory entry durable before pointing readers at it.
            os.fsync(target_fd)
            _write_archive_record(target_fd, record, gid=gid)
    return record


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
            with directory_fd(source["directory"]) as root_fd, archive.open("xb") as copy:
                _read_archive(root_fd, source["archive"], copy, expected=source)
            extract_zip(archive, payload)
        except FileNotFoundError:
            raise ReleaseImportError("The recorded ZIP is missing. Check the build share and restore that version.") from None
        except (BadZipFile, EOFError, NotImplementedError):
            raise ReleaseImportError("The shared ZIP could not be unpacked. Check the ZIP on the builder.") from None
        archive.unlink()
        yield payload
    finally:
        shutil.rmtree(workspace)


@contextmanager
def unpack_retained_release(storage: dict, source: dict, workspace: Path, *,
                            max_files: int = MAX_FILES, max_bytes: int = MAX_BYTES):
    from lib.publishing.release_storage import RetainedArchiveError, open_release_archive

    clear_workspace(workspace)
    private_directory(workspace)
    try:
        archive = workspace / "build.archive"
        payload = private_directory(workspace / "payload")
        sha = hashlib.sha256()
        count = 0
        with open_release_archive(storage) as retained, archive.open("xb") as copy:
            while chunk := retained.read(1024 * 1024):
                count += len(chunk)
                if count > source["size"]:
                    break
                sha.update(chunk)
                copy.write(chunk)
        if count != source["size"] or sha.hexdigest() != source["sha256"]:
            raise RetainedArchiveError("The retained GitHub archive no longer matches the reviewed SHA-256. Restore it from GitHub or prepare a new build.")
        extract_release_archive(archive, payload, source["asset"], max_files=max_files, max_bytes=max_bytes)
        archive.unlink()
        if storage.get("unwrap"):
            unwrap_release(payload)
        yield payload
    except (BadZipFile, EOFError, NotImplementedError):
        raise ReleaseImportError("The retained GitHub archive could not be unpacked.") from None
    finally:
        shutil.rmtree(workspace)


def unwrap_release(payload: Path) -> None:
    children = list(payload.iterdir())
    if len(children) != 1 or not children[0].is_dir():
        raise ReleaseImportError("Expected a single top-level directory in the release archive.")
    wrapper = children[0]
    names = {child.name for child in wrapper.iterdir()}
    index = 0
    temporary = payload / ".basaltwater-unwrapped"
    while temporary.name in names or temporary == wrapper:
        index += 1
        temporary = payload / f".basaltwater-unwrapped-{index}"
    wrapper.rename(temporary)
    for child in temporary.iterdir():
        child.rename(payload / child.name)
    temporary.rmdir()

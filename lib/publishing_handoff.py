"""Submit finished exports over SMB and receive them on the storage host."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager, suppress
import errno
import grp
import os
from pathlib import Path
import re
import shutil
import stat
import sys
import tempfile
import time
from uuid import uuid4
from zipfile import ZIP_DEFLATED, LargeZipFile, ZipFile, ZipInfo

from lib.atomic_io import read_json_file, write_json_atomic
from lib.publishing_archive import (
    ARCHIVE_RECORD, _TRANSFER_PART, _archive_destination, _load_archive_record, _read_archive, _receive_archive,
    _write_archive_record,
)
from lib.publishing_artifacts import checked_directory, scan
from lib.publishing_build_reports import queue_outcome, receive_reports, validate_report
from lib.publishing_github import MAX_ARCHIVE_BYTES, MAX_METADATA_BYTES, ReleaseImportError
from lib.publishing_handoff_config import STATE_DIR, inbox_paths
from lib.publishing_store import identifier
from lib.release_management import validate_release_tag
from lib.setup_directories import directory_fd


_SUBMISSION_PREFIX = "submission-"
_BUILD_SUBMISSION_PREFIX = "build-submission-"
_SUBMISSION_NAME = re.compile(r"(?:build-)?submission-[0-9a-f]{32}")
_BAD_REQUEST_ERRNOS = {errno.ELOOP, errno.ENOTDIR, errno.EISDIR, errno.ENOENT}


def mount_id(fd: int) -> int:
    with open(f"/proc/self/fdinfo/{fd}", encoding="ascii") as info:
        for line in info:
            if line.startswith("mnt_id:"):
                return int(line.partition(":")[2])
    raise RuntimeError("Could not identify publishing storage mount")


def filesystem(fd: int) -> str:
    target = str(mount_id(fd))
    with open("/proc/self/mountinfo", encoding="utf-8") as info:
        for line in info:
            if line.split(" ", 1)[0] == target:
                return line.split(" - ", 1)[1].split(" ", 1)[0]
    raise ReleaseImportError("The publishing storage mount is unavailable.")


def submit_export(export: str, inbox: str, stream: str, version: str, *, build: dict | None = None) -> dict:
    """Finish a ZIP privately, then commit it to the SMB queue in one rename."""
    stream = identifier(stream)
    version = validate_release_tag(version)
    source = checked_directory(export)
    archive = f"{version}.zip"
    try:
        mount = checked_directory(inbox)
    except (OSError, ValueError):
        raise ReleaseImportError("Mount the publishing SMB inbox before submitting a build.") from None
    # Accessing the mount as a directory also triggers its systemd automount.
    with directory_fd(str(mount)) as inbox_fd:
        if filesystem(inbox_fd) not in {"cifs", "smb3", "smb2"}:
            raise ReleaseImportError("Mount the publishing SMB inbox before submitting a build.")
        with tempfile.TemporaryDirectory(prefix=".basaltwater-submit-", dir=source.parent) as work:
            payload = Path(work) / "payload"
            payload.mkdir(mode=0o700)
            entries = scan(source, payload)
            if sum(46 + len(entry["path"].encode()) for entry in entries) > MAX_METADATA_BYTES:
                raise ReleaseImportError("The export exceeds the supported ZIP directory size.")
            if any(entry["size"] >= MAX_ARCHIVE_BYTES for entry in entries):
                raise ReleaseImportError("Each export file must fit in a standard ZIP smaller than 2 GiB.")
            zip_path = Path(work) / archive
            try:
                with ZipFile(zip_path, "x", ZIP_DEFLATED, allowZip64=False) as zip_file:
                    for entry in entries:
                        if any(part.endswith((" ", ".")) or ":" in part or "\\" in part
                               for part in entry["path"].split("/")):
                            raise ReleaseImportError("Rename export files with backslashes, colons or trailing spaces or dots.")
                        # Fixed timestamps preserve stable bytes when the same export is retried.
                        info = ZipInfo(entry["path"])
                        info.file_size = entry["size"]
                        info.external_attr = (stat.S_IFREG | (0o755 if entry["executable"] else 0o644)) << 16
                        info.compress_type = ZIP_DEFLATED
                        with (payload / entry["path"]).open("rb") as content, zip_file.open(info, "w") as member:
                            shutil.copyfileobj(content, member, length=1024 * 1024)
                        if zip_path.stat().st_size > MAX_ARCHIVE_BYTES:
                            raise ReleaseImportError("The compressed build exceeds the 2 GiB ZIP handoff limit.")
            except LargeZipFile:
                raise ReleaseImportError("The export exceeds the 2 GiB standard ZIP handoff limit.") from None
            with directory_fd(work) as work_fd:
                size, checksum = _read_archive(work_fd, archive)
                record = {"version": 1, "archive": archive, "build_id": version, "size": size, "sha256": checksum}
                # Receivers predating recipe metadata ignore this prefix and
                # leave the submission queued for the upgraded receiver.
                job = (_BUILD_SUBMISSION_PREFIX if build else _SUBMISSION_PREFIX) + uuid4().hex
                pending = "." + job
                os.mkdir(pending, mode=0o700, dir_fd=inbox_fd)
                path = f"/proc/self/fd/{inbox_fd}/{pending}"
                try:
                    with directory_fd_for_child(inbox_fd, pending) as request_fd:
                        with os.fdopen(os.open(archive, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600,
                                               dir_fd=request_fd), "wb") as upload:
                            _read_archive(work_fd, archive, upload, expected=record)
                            upload.flush()
                            os.fsync(upload.fileno())
                        meta = {"stream": stream}
                        if build:
                            meta["build"] = build
                        write_json_atomic(path + "/stream.json", meta)
                        _write_archive_record(request_fd, record)
                    os.rename(pending, job, src_dir_fd=inbox_fd, dst_dir_fd=inbox_fd)
                    os.fsync(inbox_fd)
                except BaseException:
                    # If the final rename took effect, the receiver owns the request.
                    with suppress(OSError):
                        shutil.rmtree(path)
                    raise
    return {"submission": job, "stream": stream, "build_id": version, "sha256": checksum}


@contextmanager
def directory_fd_for_child(fd: int, name: str) -> Iterator[int]:
    child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
    try:
        yield child
    finally:
        os.close(child)


def receive_inbox(incoming: str, releases: str, group: str, *, expected_mount: str) -> int:
    """Run one pass; keep rejected requests privately and retry I/O failures."""
    source, destination = inbox_paths(incoming, releases)
    try:
        gid = grp.getgrnam(group).gr_gid
    except KeyError:
        raise ReleaseImportError("The publishing release read group is missing.") from None
    with directory_fd(str(source.parent)) as root_fd:
        if expected_mount != "/" and not _on_expected_mount(root_fd, expected_mount):
            raise ReleaseImportError("The publishing data disk is unavailable.")
        disk = mount_id(root_fd)
        state = source.parent / STATE_DIR
        with _archive_destination(str(state), -1, create=False, private=True) as state_fd, \
                _archive_destination(str(destination), gid, create=False) as release_fd, \
                directory_fd_for_child(root_fd, source.name) as inbox_fd:
            if any(mount_id(fd) != disk for fd in (state_fd, release_fd, inbox_fd)):
                raise ReleaseImportError("Publishing directories must be on the configured data disk.")
            try:
                receive_reports(inbox_fd, state_fd, destination, gid, disk)
            except OSError:
                print("Could not process some publishing build reports. The receiver will retry.", file=sys.stderr)
            received = 0
            with os.scandir(state_fd) as entries:
                for entry in entries:
                    if entry.name.startswith(".done-") and _SUBMISSION_NAME.fullmatch(entry.name.removeprefix(".done-")):
                        _remove_finished(state_fd, entry.name)
            for _, name in _pending_requests(inbox_fd):
                try:
                    if not os.path.lexists(state / name):
                        os.rename(name, name, src_dir_fd=inbox_fd, dst_dir_fd=state_fd)
                        os.fsync(state_fd)
                        os.fsync(inbox_fd)
                except FileNotFoundError:
                    continue
                except OSError:
                    print(f"Could not claim {name}. Check the inbox permissions.", file=sys.stderr)
            claimed = _pending_requests(state_fd)
            for _, name in claimed:
                report = None
                try:
                    with directory_fd_for_child(state_fd, name) as request_fd:
                        if mount_id(request_fd) != disk:
                            raise ValueError("Submission directory is on a different filesystem")
                        meta = read_json_file("stream.json", max_bytes=512, dir_fd=request_fd)
                        if not isinstance(meta, dict) or set(meta) not in ({"stream"}, {"stream", "build"}):
                            raise ValueError("Invalid publishing submission")
                        stream = identifier(meta["stream"])
                        record = _load_archive_record(request_fd)
                        report = _submission_report(meta.get("build"), stream, record["build_id"])
                        if record["archive"] != record["build_id"] + ".zip":
                            raise ValueError("Submission ZIP name must match its version")
                        if set(os.listdir(request_fd)) != {ARCHIVE_RECORD, "stream.json", record["archive"]}:
                            raise ValueError("Publishing submission contains unexpected files")
                        _store_submission(destination / stream, request_fd, record, gid, disk)
                except (OSError, RuntimeError, ValueError) as exc:
                    if isinstance(exc, ValueError) or (isinstance(exc, OSError) and exc.errno in _BAD_REQUEST_ERRNOS):
                        if not _settle_report(state_fd, report, "rejected", destination, gid, disk):
                            continue
                        os.rename(name, ".rejected-" + name, src_dir_fd=state_fd, dst_dir_fd=state_fd)
                        os.fsync(state_fd)
                        reason = str(exc) if isinstance(exc, ReleaseImportError) else "Check the completed request and version."
                        print(f"Rejected {name}. {reason}", file=sys.stderr)
                    else:
                        print(f"Could not receive {name}. Check storage; the receiver will retry.", file=sys.stderr)
                        break
                else:
                    if not _settle_report(state_fd, report, "received", destination, gid, disk):
                        continue
                    # Keep the claim until both the ZIP and its terminal report
                    # are durable, then mark it done before deleting anything.
                    done = ".done-" + name
                    os.rename(name, done, src_dir_fd=state_fd, dst_dir_fd=state_fd)
                    os.fsync(state_fd)
                    _remove_finished(state_fd, done)
                    received += 1
                    print(f"Received {name} for {stream} {record['build_id']}", file=sys.stderr)
    return received


def _submission_report(build: object, stream: str, version: str) -> dict | None:
    if not isinstance(build, dict) or set(build) != {"job", "started"} or type(build["started"]) not in (int, float):
        return None
    try:
        return validate_report({"schema": 1, "stream": stream, "version": version, "job": build["job"],
                                "started": build["started"], "state": "submitted",
                                "updated": max(time.time(), build["started"])}, incoming=True)
    except ValueError:
        return None


def _settle_report(state_fd: int, report: dict | None, state: str, destination: Path, gid: int, disk: int) -> bool:
    if report:
        try:
            queue_outcome(state_fd, report, state, destination, gid, disk)
        except OSError:
            print(f"Could not record build job {report['job']}. The receiver will retry.", file=sys.stderr)
            return False
    return True


def _remove_finished(fd: int, name: str) -> None:
    # A finished request originally came from an unprivileged writer. Delete
    # its protocol files only and refuse newly added files or subdirectories.
    try:
        with directory_fd_for_child(fd, name) as request:
            for filename in os.listdir(request):
                if filename in {ARCHIVE_RECORD, "stream.json"} or filename.endswith(".zip"):
                    with suppress(FileNotFoundError, IsADirectoryError):
                        os.unlink(filename, dir_fd=request)
        os.rmdir(name, dir_fd=fd)
    except OSError as exc:
        if exc.errno not in {errno.ENOTEMPTY, errno.EEXIST}:
            raise
        quarantined = name.replace(".done-", ".leftovers-", 1)
        os.rename(name, quarantined, src_dir_fd=fd, dst_dir_fd=fd)
        print(f"Retained unexpected files in {quarantined} for inspection.", file=sys.stderr)


def _pending_requests(fd: int) -> list[tuple[int, str]]:
    found = []
    with os.scandir(fd) as entries:
        for entry in entries:
            if not _SUBMISSION_NAME.fullmatch(entry.name):
                continue
            with suppress(FileNotFoundError):
                info = entry.stat(follow_symlinks=False)
                if stat.S_ISDIR(info.st_mode):
                    found.append((info.st_mtime_ns, entry.name))
    return sorted(found)


def _on_expected_mount(root_fd: int, path: str) -> bool:
    with directory_fd(path) as target, directory_fd(str(Path(path).parent)) as parent:
        mount = mount_id(target)
        return mount_id(root_fd) == mount and mount != mount_id(parent)


def _store_submission(channel: Path, request_fd: int, record: dict, gid: int, expected_mount: int) -> None:
    with _archive_destination(str(channel), gid) as target_fd:
        if mount_id(target_fd) != expected_mount:
            raise ReleaseImportError("The build stream must stay on its publishing storage disk.")
        current = _load_archive_record(target_fd, optional=True)
        receipt = ".received-" + record["build_id"] + ".json"
        try:
            previous = read_json_file(receipt, max_bytes=4096, dir_fd=target_fd)
        except FileNotFoundError:
            previous = None
        if previous is not None and previous != record:
            raise ReleaseImportError("The destination already has a different ZIP for this version.")
        with suppress(FileNotFoundError):
            os.unlink(_TRANSFER_PART, dir_fd=target_fd)
        _receive_archive(request_fd, target_fd, record, gid=gid)
        os.fsync(target_fd)
        # A completed version can be repaired or retried without displacing a newer one.
        if previous is None:
            if current != record:
                _write_archive_record(target_fd, record, gid=gid)
            write_json_atomic(f"/proc/self/fd/{target_fd}/{receipt}", record)

"""Keep compressed GitHub release archives on a selected publishing mount."""

from __future__ import annotations

from contextlib import contextmanager, suppress
import os
from pathlib import Path
import stat

from lib.publishing_github import ReleaseImportError
from lib.publishing_store import PublishingStore, identifier, now
from lib.setup_directories import directory_fd
from lib.validation import validate_filesystem_path


class RetainedArchiveError(ReleaseImportError):
    """The saved mount is readable but the reviewed archive needs restoration."""


def release_mount(value: str) -> str:
    validate_filesystem_path(value)
    path = Path(value)
    if not path.is_absolute() or path == Path("/") or ".." in path.parts:
        raise ValueError("Select the absolute HDD or SMB mount point for GitHub archives.")
    return str(path)


@contextmanager
def release_storage(mount: str, *, create: bool = False, missing_ok: bool = False):
    from lib.publishing_handoff import mount_id

    root = Path(release_mount(mount))
    folder = ".basaltwater-github-archives"
    try:
        with directory_fd(str(root)) as root_fd, directory_fd(str(root.parent)) as parent_fd:
            current_mount = mount_id(root_fd)
            if current_mount == mount_id(parent_fd):
                raise ReleaseImportError("Mount the configured GitHub archive storage before using it.")
            if create:
                with suppress(FileExistsError):
                    os.mkdir(folder, mode=0o700, dir_fd=root_fd)
                os.fsync(root_fd)
            try:
                fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=root_fd)
            except FileNotFoundError:
                if not missing_ok:
                    raise RetainedArchiveError("The retained GitHub archive directory is missing. Restore the build from GitHub.") from None
                fd = None
    except OSError:
        raise ReleaseImportError("GitHub archive storage is unavailable. Check the mount and its private archive directory.") from None
    if fd is None:
        yield None, None
        return
    try:
        info = os.fstat(fd)
        if mount_id(fd) != current_mount or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ReleaseImportError("The GitHub archive directory must be private and owned by the publishing account.")
        yield Path(f"/proc/self/fd/{fd}"), fd
    finally:
        os.close(fd)


def retained_name(artifact_id: str, *, partial: bool = False) -> str:
    return identifier(artifact_id) + (".part" if partial else ".archive")


def remove_release_archive(storage: dict) -> None:
    with release_storage(storage["mount"], missing_ok=True) as (root, fd):
        if root is None:
            return
        for partial in ((True,) if storage.get("partial_only") else (False, True)):
            (root / retained_name(storage["id"], partial=partial)).unlink(missing_ok=True)
        os.fsync(fd)


def queue_archive_cleanup(store: PublishingStore, db, storage: dict) -> None:
    store.put(db, "archive_cleanup", {"id": storage["id"], "mount": storage["mount"], "retry_at": now(),
                                     "partial_only": bool(storage.get("partial_only"))})


def clean_release_archives(store: PublishingStore) -> None:
    """Run under the preparation lease, without holding the state lock over mount I/O."""
    with store.transaction() as db:
        pending = [item for item in store.records(db, "archive_cleanup") if item["retry_at"] <= now()]
    for storage in pending:
        try:
            remove_release_archive(storage)
        except (OSError, ValueError):
            with store.transaction() as db:
                storage["retry_at"] = now() + 300
                store.put(db, "archive_cleanup", storage)
        else:
            with store.transaction() as db:
                db.execute("DELETE FROM records WHERE kind='archive_cleanup' AND id=?", (storage["id"],))


@contextmanager
def open_release_archive(storage: dict):
    with release_storage(storage["mount"]) as (_, fd):
        try:
            file_fd = os.open(retained_name(storage["id"]), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        except FileNotFoundError:
            raise RetainedArchiveError("The retained GitHub archive is missing. Restore it from GitHub or prepare a new build.") from None
        with os.fdopen(file_fd, "rb") as archive:
            info = os.fstat(file_fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid()
                    or info.st_mode & 0o077):
                raise ReleaseImportError("The retained GitHub archive must be an owned private regular file.")
            yield archive

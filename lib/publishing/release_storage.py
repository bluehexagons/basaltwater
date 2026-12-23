"""Keep compressed GitHub release archives on a selected publishing mount."""

from __future__ import annotations

from contextlib import ExitStack, contextmanager, suppress
import json
import os
from pathlib import Path
import shutil
import stat

from lib.publishing.github import ReleaseImportError
from lib.publishing.store import PublishingStore, identifier, now, private_directory
from lib.setup_directories import directory_fd
from lib.validation import validate_filesystem_path

ARCHIVE_DIRECTORY = ".basaltwater-github-archives"
_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


class RetainedArchiveError(ReleaseImportError):
    """The saved mount is readable but the reviewed archive needs restoration."""


class ArchiveMountPending(ReleaseImportError):
    """The selected archive mount has not come up yet."""


def release_mount(value: str) -> str:
    validate_filesystem_path(value)
    path = Path(value)
    if not path.is_absolute() or path == Path("/") or ".." in path.parts:
        raise ValueError("Select the absolute HDD or SMB mount point for GitHub archives.")
    return str(path)


@contextmanager
def archive_mount_directory(mount: str):
    from lib.publishing.handoff import mount_id

    root = Path(release_mount(mount))
    with ExitStack() as descriptors:
        try:
            root_fd = descriptors.enter_context(directory_fd(str(root)))
            parent_fd = descriptors.enter_context(directory_fd(str(root.parent)))
        except FileNotFoundError:
            raise ArchiveMountPending("Mount the configured GitHub archive storage before using it.") from None
        current_mount = mount_id(root_fd)
        if current_mount == mount_id(parent_fd):
            raise ArchiveMountPending("Mount the configured GitHub archive storage before using it.")
        yield root_fd, current_mount


@contextmanager
def release_storage(mount: str, *, create: bool = False, missing_ok: bool = False):
    from lib.publishing.handoff import mount_id

    try:
        with archive_mount_directory(mount) as (root_fd, current_mount):
            try:
                fd = os.open(ARCHIVE_DIRECTORY, _DIRECTORY_FLAGS, dir_fd=root_fd)
            except FileNotFoundError:
                if create:
                    try:
                        with suppress(FileExistsError):
                            os.mkdir(ARCHIVE_DIRECTORY, mode=0o700, dir_fd=root_fd)
                    except PermissionError:
                        raise ReleaseImportError(
                            "Cannot create the GitHub archive directory. Reapply VM setup for a managed data disk or check share permissions."
                        ) from None
                    os.fsync(root_fd)
                    fd = os.open(ARCHIVE_DIRECTORY, _DIRECTORY_FLAGS, dir_fd=root_fd)
                elif missing_ok:
                    fd = None
                else:
                    raise RetainedArchiveError("The retained GitHub archive directory is missing. Restore the build from GitHub.") from None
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


def configure_archive_default(home: str, mount: str) -> None:
    """Save the default from the publishing account after verifying write access."""
    store = PublishingStore(home)
    if mount:
        with release_storage(mount) as (directory, _):
            if not os.access(directory, os.W_OK | os.X_OK):
                raise ValueError("The publishing user needs write access to the GitHub archive directory.")
    elif not os.path.lexists(store.root / "state.sqlite3"):
        return
    with store.transaction() as db:
        if mount:
            store.put(db, "settings", {"id": "github-archive-default", "mount": mount})
        else:
            db.execute("DELETE FROM records WHERE kind='settings' AND id='github-archive-default'")


def archive_default(db) -> str:
    row = db.execute("SELECT document FROM records WHERE kind='settings' AND id='github-archive-default'").fetchone()
    return release_mount(json.loads(row[0])["mount"]) if row else ""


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
            if storage.get("snapshot"):
                path = private_directory(store.root / "artifacts") / identifier(storage["id"])
                if path.exists() or path.is_symlink():
                    shutil.rmtree(path)
            else:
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

"""Indexed replay evidence for terminal jobs removed from the live ledger."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import closing, contextmanager
import os
import sqlite3
import stat
from urllib.parse import quote


def check_archive_file(directory: int, name: str, *, required: bool) -> None:
    try:
        info = os.stat(name, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        if required:
            raise ValueError("Build job archive is missing; restore it before continuing") from None
        return
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
            or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != 0o600):
        raise ValueError("Build job archive has unsafe file metadata")


@contextmanager
def open_archive(directory: int, name: str, *, initialize: bool = False,
                 readonly: bool = False) -> Iterator[sqlite3.Connection]:
    """Open the archive under the job ledger lock in its protected directory."""
    check_archive_file(directory, name, required=not initialize)
    check_archive_file(directory, name + "-journal", required=False)
    if initialize:
        try:
            fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                         0o600, dir_fd=directory)
        except FileExistsError:
            pass
        else:
            os.close(fd)
    mode = "ro" if readonly else "rw"
    uri = f"file:/proc/self/fd/{directory}/{quote(name, safe='')}?mode={mode}"
    try:
        with closing(sqlite3.connect(uri, uri=True, timeout=0)) as connection:
            if connection.execute("PRAGMA journal_mode").fetchone() != ("delete",):
                raise ValueError("Build job archive has an unsupported journal mode")
            if not readonly:
                connection.execute("PRAGMA synchronous = FULL")
            version, = connection.execute("PRAGMA user_version").fetchone()
            if version == 0 and initialize:
                connection.executescript("""
                    BEGIN IMMEDIATE;
                    CREATE TABLE receipts (
                        request_id BLOB PRIMARY KEY,
                        owner TEXT NOT NULL,
                        request_digest BLOB NOT NULL,
                        source_size INTEGER NOT NULL,
                        intent_digest BLOB NOT NULL,
                        receipt BLOB NOT NULL
                    ) WITHOUT ROWID;
                    PRAGMA user_version = 1;
                    COMMIT;
                """)
                os.fsync(directory)
            elif version != 1:
                raise ValueError("Build job archive has an unsupported schema")
            yield connection
    except sqlite3.Error as exc:
        if getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_FULL:
            raise OSError("Build job archive filesystem is full") from None
        raise ValueError("Build job archive is unavailable or inconsistent") from None

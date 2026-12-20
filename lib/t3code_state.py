"""Check the on-disk layout before a managed T3 Code service can start."""

from __future__ import annotations

import os
from pathlib import Path
import stat

from lib.validation import validate_filesystem_path


T3_V2_DATABASE = "statev2.sqlite"
T3_V1_DATABASE = "state.sqlite"
T3_STATE_RECOVERY = (
    "Preserve the T3 data directory and use the pre-cut recovery guide at "
    "https://github.com/bluehexagons/basaltwater/blob/v2.0.0-rc.7/"
    "docs/agents/t3-service.md (Orchestration V2 thread migration)."
)
_SQLITE_SIDECARS = ("-wal", "-shm", "-journal")


def _present(path: Path) -> bool:
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def t3_v2_database(base: Path, *, uid: int, allow_symlinks: bool = False) -> Path | None:
    """Return the V2 path, or None for fresh state, without opening SQLite."""
    validate_filesystem_path(str(base))
    userdata = base / "userdata"
    database = userdata / T3_V2_DATABASE
    legacy = userdata / T3_V1_DATABASE
    try:
        if not base.is_absolute():
            raise ValueError("T3 service base directory must be absolute")
        for directory in (base, userdata):
            try:
                info = directory.lstat()
            except FileNotFoundError:
                return None
            if allow_symlinks and stat.S_ISLNK(info.st_mode):
                info = directory.stat()
            if (not stat.S_ISDIR(info.st_mode) or info.st_uid != uid
                    or not info.st_mode & stat.S_IXUSR):
                raise ValueError("T3 data directory is not an accessible owned directory")

        if not _present(database):
            if any(_present(userdata / (database.name + suffix)) for suffix in _SQLITE_SIDECARS):
                raise ValueError("T3 V2 database has orphaned SQLite sidecars")
            if any(_present(userdata / (legacy.name + suffix)) for suffix in ("", *_SQLITE_SIDECARS)):
                raise ValueError("T3 Orchestrator V1 data requires the transitional release")
            return None

        target = database.resolve(strict=True) if allow_symlinks else database
        info = target.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != uid
                or not info.st_mode & stat.S_IRUSR):
            raise ValueError("T3 V2 database is not a readable owned file")
        try:
            same_as_legacy = os.path.samestat(info, legacy.lstat())
        except FileNotFoundError:
            same_as_legacy = False
        if same_as_legacy:
            raise ValueError("T3 V2 database points to the retained V1 database")
        descriptor = os.open(target, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        with os.fdopen(descriptor, "rb") as source:
            if not os.path.samestat(os.fstat(source.fileno()), info):
                raise ValueError("T3 V2 database changed during inspection")
            if source.read(16) != b"SQLite format 3\x00":
                raise ValueError("T3 V2 database has no valid SQLite header")
        return database
    except (OSError, RuntimeError, ValueError) as exc:
        reason = str(exc) if isinstance(exc, ValueError) else "T3 data layout could not be inspected"
        raise RuntimeError(f"{reason}. {T3_STATE_RECOVERY}") from None

"""Check the on-disk layout before a managed T3 Code service can start."""

from __future__ import annotations

from collections.abc import Iterable, Iterator
import os
from pathlib import Path
import shlex
import stat

from lib.atomic_io import read_regular_file
from lib.validation import validate_filesystem_path


T3_V2_DATABASE = "statev2.sqlite"
T3_V1_DATABASE = "state.sqlite"
T3_USER_UNIT_RELATIVE = Path(".config/systemd/user/t3code.service")
T3_STATE_RECOVERY = (
    "Preserve the T3 data directory and use the pre-cut recovery guide at "
    "https://github.com/bluehexagons/basaltwater/blob/v2.0.0-rc.7/"
    "docs/agents/t3-service.md (Orchestration V2 thread migration)."
)
_SQLITE_SIDECARS = ("-wal", "-shm", "-journal")


def t3_base_dir_arguments(arguments: Iterable[str]) -> Iterator[str]:
    """Yield explicit data directories in a managed T3 start command."""
    tokens = iter(arguments)
    for argument in tokens:
        flag, separator, destination = argument.partition("=")
        if flag in {"--base-dir", "--home-dir"}:
            yield destination if separator else next(tokens, "")


def managed_debian_t3_base(home: Path) -> Path:
    """Check that the installed unit agrees with the base used by service install."""
    base = home / ".t3"
    unit = home / T3_USER_UNIT_RELATIVE
    allowed = {str(base).replace("%", "%%"), "%h/.t3"}
    dropins = unit.with_name(unit.name + ".d")
    try:
        try:
            configs = [path for path in dropins.iterdir() if path.suffix == ".conf"]
        except FileNotFoundError:
            configs = []
        for path in (unit, *configs):
            try:
                content = read_regular_file(str(path), max_bytes=65536).decode("utf-8")
            except FileNotFoundError:
                continue
            for line in content.replace("\\\n", " ").splitlines():
                option, _, value = line.strip().partition("=")
                if option.strip() == "Environment":
                    if any(item.startswith("T3CODE_HOME=") and item.partition("=")[2] not in allowed
                           for item in shlex.split(value)):
                        raise ValueError("different service home")
                if option.strip() == "ExecStart":
                    if any(directory not in allowed for directory in t3_base_dir_arguments(shlex.split(value))):
                        raise ValueError("different start directory")
                if option.strip() == "EnvironmentFile" and value.strip():
                    raise ValueError("external service environment")
    except (OSError, ValueError):
        raise RuntimeError(f"Could not verify the managed T3 service data directory. {T3_STATE_RECOVERY}") from None
    return base


def _present(path: Path) -> bool:
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def t3_v2_database(base: Path, *, uid: int, allow_symlinks: bool = False) -> Path | None:
    """Return the V2 path, or None for fresh state, without opening SQLite."""
    userdata = base / "userdata"
    database = userdata / T3_V2_DATABASE
    legacy = userdata / T3_V1_DATABASE
    try:
        validate_filesystem_path(str(base))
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
            same_as_legacy = os.path.samestat(info, legacy.stat())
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

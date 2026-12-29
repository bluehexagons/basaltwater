"""Dated restore points for backups that keep earlier versions.

Each restore point is a complete directory tree. Files that did not change are
hard links to the previous one, so they take no extra space. A copy is built
under a hidden name and renamed when it is complete, and an expired one is
renamed before it is deleted. A directory with a dated name is therefore always
whole, whatever interrupted the work.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import datetime, timezone
import os
import re
import stat
import subprocess
import tempfile

from lib.atomic_io import write_json_atomic

MARKER = ".basaltwater-restore-points.json"
INCOMPLETE = ".incomplete-"
EXPIRED = ".expired-"
REUSED_ATTEMPTS = 2
# rsync reports 24 when files disappear during the copy, which is normal for a
# directory in use. Every file that still exists was copied.
COMPLETE_EXITS = {0, 24}
_NAME = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{6}Z")
_MOUNT_ENTRIES = {"lost+found", ".basaltwater-storage.json"}


class CopyFailed(RuntimeError):
    """The copy ended early; its files stay available to the next attempt."""

    def __init__(self, returncode: int) -> None:
        super().__init__(f"Copy failed with exit code {returncode}")
        self.returncode = returncode


def _directories(destination: str, prefix: str = "") -> list[str]:
    """Return matching real directories, oldest first."""
    with os.scandir(destination) as entries:
        return sorted(entry.name for entry in entries
                      if entry.name.startswith(prefix) and _NAME.fullmatch(entry.name[len(prefix):])
                      and entry.is_dir(follow_symlinks=False))


def restore_points(destination: str) -> list[str]:
    """Return the names of complete restore points, oldest first."""
    return _directories(destination)


def refuse_mirror_over_restore_points(source: str, destination: str) -> None:
    """Stop a mirror from deleting restore points kept by an earlier declaration."""
    if (os.path.lexists(os.path.join(destination, MARKER))
            and not os.path.lexists(os.path.join(source, MARKER))):
        raise ValueError(f"{destination} holds restore points, which a mirror would delete. "
                         "Restore keep=N or choose another destination")


def _create(destination: str, group: int | None) -> None:
    """Create a destination that only root and the source's group can open.

    A source such as a repository directory is often private only because of
    the home directory above it, which its copy leaves behind.
    """
    os.makedirs(os.path.dirname(destination), mode=0o755, exist_ok=True)
    try:
        os.mkdir(destination, mode=0o700)
    except FileExistsError:
        return
    if group is not None:
        try:
            os.chown(destination, -1, group)
            os.chmod(destination, 0o750)
        except OSError:
            # Network filesystems can set owners and permissions themselves.
            pass


def _claim(destination: str, group: int | None) -> None:
    """Create or recognize a directory used only for restore points."""
    _create(destination, group)
    marker = os.path.join(destination, MARKER)
    if os.path.lexists(marker):
        if not stat.S_ISREG(os.lstat(marker).st_mode):
            raise ValueError(f"Not a regular file: {marker}")
        return
    if set(os.listdir(destination)) - _MOUNT_ENTRIES:
        raise ValueError(f"{destination} already holds other files. Choose an empty directory for restore points")
    descriptor, probe = tempfile.mkstemp(prefix=".link-test-", dir=destination)
    os.close(descriptor)
    try:
        os.link(probe, probe + "-link")
        os.unlink(probe + "-link")
    except OSError as exc:
        raise ValueError(f"Restore points need hard links, which the filesystem at {destination} "
                         f"does not support: {exc.strerror}") from exc
    finally:
        os.unlink(probe)
    write_json_atomic(marker, {"version": 1}, mode=0o644)


def _delete(destination: str, names: Sequence[str]) -> list[str]:
    """Delete directories without crossing into other filesystems; return failures."""
    failed = []
    for name in names:
        if subprocess.run(["/usr/bin/rm", "-rf", "--one-file-system", "--",
                           os.path.join(destination, name)], check=False).returncode:
            failed.append(name)
    return failed


def _expire(destination: str, keep: int, created: str = "") -> list[str]:
    """Reduce restore points to the newest ones and the one just created."""
    names = [name for name in restore_points(destination) if name != created]
    for name in names[:len(names) - keep + bool(created)] if len(names) + bool(created) > keep else ():
        os.rename(os.path.join(destination, name), os.path.join(destination, EXPIRED + name))
    return _delete(destination, _directories(destination, EXPIRED))


def _keep_previous_copies(previous: str, incomplete: str, paths: Sequence[str]) -> None:
    """Link paths left out of this copy from the previous restore point."""
    for path in paths:
        if (os.path.lexists(os.path.join(previous, path))
                and not os.path.lexists(os.path.join(incomplete, path))):
            subprocess.run(["/usr/bin/cp", "-a", "--link", "--parents", "--", path, incomplete],
                           cwd=previous, check=True)


def create_restore_point(
    destination: str, keep: int, copy: Callable[[str, list[str]], int], *,
    skipped: Sequence[str] = (), expire: bool = True, now: datetime | None = None,
    group: int | None = None,
) -> str:
    """Add one restore point and return a warning, or an empty string.

    ``copy`` receives an empty target and the directories whose unchanged files
    it can link to. ``skipped`` lists relative paths it leaves out. ``group``
    may open a destination that this call creates.
    """
    _claim(destination, group)
    name = (now or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H%M%SZ")
    failed = _expire(destination, keep) if expire else []
    points = restore_points(destination)
    attempts = _directories(destination, INCOMPLETE)
    if name in points or INCOMPLETE + name in attempts:
        raise ValueError(f"A restore point named {name} already exists")
    # A clock that was once wrong can leave a restore point dated in the future.
    previous = max((point for point in points if point < name), default=points[-1] if points else None)
    failed += _delete(destination, attempts[:-REUSED_ATTEMPTS])
    attempts = attempts[-REUSED_ATTEMPTS:]
    links = [os.path.join(destination, link) for link in (previous, *reversed(attempts)) if link]
    incomplete = os.path.join(destination, INCOMPLETE + name)
    returncode = copy(incomplete, links)
    if returncode not in COMPLETE_EXITS:
        raise CopyFailed(returncode)
    if previous:
        _keep_previous_copies(os.path.join(destination, previous), incomplete, skipped)
    # Reach the disk before older restore points are deleted.
    subprocess.run(["/usr/bin/sync", "--file-system", incomplete], check=True)
    os.rename(incomplete, os.path.join(destination, name))
    failed += _delete(destination, attempts)
    if expire:
        failed += _expire(destination, keep, name)
    if failed := list(dict.fromkeys(failed)):
        return (f"Could not delete {len(failed)} old backup director{'y' if len(failed) == 1 else 'ies'} "
                f"in {destination}: {', '.join(failed[:3])}")
    return ""

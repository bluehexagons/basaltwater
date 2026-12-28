"""Crash-safe helpers for persistent files and release trees."""

from __future__ import annotations

import ctypes
import errno
import json
import math
import os
import stat
import tempfile

from lib.types import JSON
from lib.validation import validate_filesystem_path


DEFAULT_JSON_MAX_BYTES = 1024 * 1024
_AT_FDCWD = -100
_RENAME_NOREPLACE = 1
_RENAME_EXCHANGE = 2


def _json_object(pairs: list[tuple[str, JSON]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("JSON contains duplicate object keys")
        result[key] = value
    return result


def _reject_json_constant(value: str) -> None:
    raise ValueError("JSON contains a non-finite number")


def _finite_json_float(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("JSON contains a non-finite number")
    return number


def parse_json(content: str | bytes) -> JSON:
    """Parse strict UTF-8 JSON without ambiguous keys or non-finite numbers."""
    if isinstance(content, bytes):
        content = content.decode("utf-8")
    try:
        return json.loads(content, object_pairs_hook=_json_object,
                          parse_constant=_reject_json_constant, parse_float=_finite_json_float)
    except RecursionError as exc:
        raise ValueError("JSON nesting is too deep") from exc


def read_json_file(path: str, *, max_bytes: int = DEFAULT_JSON_MAX_BYTES, dir_fd: int | None = None) -> JSON:
    """Read bounded JSON from a regular file without following the final symlink."""
    return parse_json(read_regular_file(path, max_bytes=max_bytes, dir_fd=dir_fd, label="JSON"))


def read_regular_file(path: str, *, max_bytes: int, dir_fd: int | None = None, label: str = "Input") -> bytes:
    """Read a bounded regular file without following the final symlink or blocking on a FIFO."""
    validate_filesystem_path(path)
    if type(max_bytes) is not int or max_bytes <= 0:
        raise ValueError(f'{label} read limit must be a positive integer')
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ValueError(f'{label} path must be a regular file: {path}')
        with os.fdopen(descriptor, 'rb') as stream:
            descriptor = -1
            content = stream.read(max_bytes + 1)
        if len(content) > max_bytes:
            raise ValueError(f'{label} file exceeds {max_bytes} bytes: {path}')
        return content
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def write_text_atomic(
    path: str, content: str, *, mode: int = 0o600,
    uid: int = -1, gid: int = -1,
) -> None:
    """Encode text and persist it through :func:`write_bytes_atomic`."""
    write_bytes_atomic(path, content.encode("utf-8"), mode=mode, uid=uid, gid=gid)


def write_bytes_atomic(
    path: str, content: bytes, *, mode: int = 0o600,
    uid: int = -1, gid: int = -1,
) -> None:
    """Write bytes using a same-directory temporary file and atomic replace.

    The temporary file is flushed and fsynced before replacement, and the
    containing directory is synced after replacement so an interrupted write
    cannot leave a partial target file behind.
    """

    if not isinstance(content, bytes):
        raise TypeError("Atomic file content must be bytes")
    target_path = os.path.abspath(path)
    validate_filesystem_path(target_path)
    parent_dir = os.path.dirname(target_path)
    ensure_directory_durable(parent_dir)

    file_descriptor, temporary_path = tempfile.mkstemp(
        dir=parent_dir,
        prefix=f".{os.path.basename(target_path)}-",
    )
    descriptor_open = True
    try:
        with os.fdopen(file_descriptor, "wb") as file_obj:
            descriptor_open = False
            file_obj.write(content)
            file_obj.flush()
            if uid != -1 or gid != -1:
                os.fchown(file_obj.fileno(), uid, gid)
            os.fchmod(file_obj.fileno(), mode)
            os.fsync(file_obj.fileno())
        os.replace(temporary_path, target_path)
        _fsync_directory(parent_dir)
    finally:
        if descriptor_open:
            os.close(file_descriptor)
        try:
            os.unlink(temporary_path)
        except FileNotFoundError:
            pass


def write_json_atomic(
    path: str,
    value: JSON,
    *,
    mode: int = 0o600,
    sort_keys: bool = False,
    indent: int | None = 2,
    max_bytes: int | None = None,
    uid: int = -1,
    gid: int = -1,
) -> None:
    """Check the serialized size against the reader's limit before replacing state."""

    content = (json.dumps(value, indent=indent, sort_keys=sort_keys, allow_nan=False) + "\n").encode("utf-8")
    if max_bytes is not None:
        if type(max_bytes) is not int or max_bytes <= 0:
            raise ValueError("JSON read limit must be a positive integer")
        if len(content) > max_bytes:
            raise ValueError(f"JSON file exceeds {max_bytes} bytes: {path}")
    write_bytes_atomic(path, content, mode=mode, uid=uid, gid=gid)


def create_file_durable(name: str, content: bytes, *, dir_fd: int, mode: int = 0o600) -> None:
    """Publish a complete new file in an open directory without replacing a name.

    Content is written and synced before the file has a name, so a full disk or
    crash cannot leave a partial record that a later scan rejects. Filesystems
    without unnamed files get a named one that is removed again on failure. A
    directory sync failure is ambiguous and leaves the complete file in place.
    """
    flags = os.O_WRONLY | os.O_CLOEXEC
    try:
        descriptor = os.open(".", flags | os.O_TMPFILE, mode, dir_fd=dir_fd)
        named = False
    except OSError as exc:
        if exc.errno not in {errno.EOPNOTSUPP, errno.EISDIR}:
            raise
        descriptor = os.open(name, flags | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode, dir_fd=dir_fd)
        named = True
    try:
        try:
            os.fchmod(descriptor, mode)
            view = memoryview(content)
            while view:
                view = view[os.write(descriptor, view):]
            os.fsync(descriptor)
            if not named:
                os.link(f"/proc/self/fd/{descriptor}", name, dst_dir_fd=dir_fd, follow_symlinks=True)
        except BaseException:
            if named:
                os.unlink(name, dir_fd=dir_fd)
            raise
        if not os.path.samestat(os.fstat(descriptor), os.stat(name, dir_fd=dir_fd, follow_symlinks=False)):
            raise ValueError(f"New file changed while persisting: {name}")
        os.fsync(dir_fd)
    finally:
        os.close(descriptor)


def storage_exhausted(*errors: BaseException | None) -> bool:
    """Report whether a full filesystem or quota caused any of the errors."""
    for error in errors:
        while error is not None:
            if isinstance(error, OSError) and error.errno in {errno.ENOSPC, errno.EDQUOT}:
                return True
            error = error.__cause__ or error.__context__
    return False


def ensure_directory_durable(path: str) -> None:
    """Create directories and sync each new entry in its containing directory.

    Syncing a newly written file's immediate parent alone does not persist that
    parent's own entry when the directory hierarchy was also just created.
    """
    directory = os.path.abspath(path)
    validate_filesystem_path(directory)
    missing = []
    current = directory
    while not os.path.lexists(current):
        missing.append(current)
        current = os.path.dirname(current)
    os.makedirs(directory, exist_ok=True)
    for created in reversed(missing):
        _fsync_directory(os.path.dirname(created))


def remove_file_durable(path: str) -> bool:
    """Remove one file and sync its directory so deletion survives a crash."""

    target_path = os.path.abspath(path)
    try:
        os.unlink(target_path)
    except FileNotFoundError:
        return False
    _fsync_directory(os.path.dirname(target_path))
    return True


def rename_path_durable(source: str, destination: str) -> None:
    """Rename an artifact and sync both parent directories before proceeding.

    A sync failure can occur after the rename has taken effect. Operation owners
    must reconcile the recorded paths before attempting recovery.
    """
    validate_filesystem_path(source)
    validate_filesystem_path(destination)
    os.rename(source, destination)
    for parent in dict.fromkeys((
        os.path.dirname(os.path.abspath(source)),
        os.path.dirname(os.path.abspath(destination)),
    )):
        _fsync_directory(parent)


def _renameat2(source_fd: int, source: str, destination_fd: int, destination: str, flags: int) -> None:
    rename = getattr(ctypes.CDLL(None, use_errno=True), "renameat2", None)
    if rename is None:
        raise OSError(errno.ENOSYS, os.strerror(errno.ENOSYS), destination)
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    if rename(source_fd, os.fsencode(source), destination_fd, os.fsencode(destination), flags) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), destination)


def rename_noreplace(parent_fd: int, source: str, destination: str) -> None:
    """Publish an entry of an open directory without replacing an existing name."""
    _renameat2(parent_fd, source, parent_fd, destination, _RENAME_NOREPLACE)


def exchange_paths(first: str, second: str) -> bool:
    """Swap two existing paths in one step, so that neither name is ever missing.

    Returns False without a change when the filesystem cannot swap. The caller
    syncs the parent directories.
    """
    validate_filesystem_path(first)
    validate_filesystem_path(second)
    try:
        _renameat2(_AT_FDCWD, first, _AT_FDCWD, second, _RENAME_EXCHANGE)
    except OSError as exc:
        if exc.errno in {errno.EINVAL, errno.ENOSYS, errno.EOPNOTSUPP}:
            return False
        raise
    return True


def fsync_tree(path: str) -> None:
    """Flush release contents and directories before discarding its backup.

    Links created by build tooling are flushed with their parent directory;
    their targets are never followed. Special files are refused without waiting
    on a FIFO. The caller owns the tree and must have finished writing it.
    """
    validate_filesystem_path(path, must_exist=True)
    if os.path.islink(path) or not os.path.isdir(path):
        raise ValueError(f"Release tree must be a directory, not a link: {path}")

    def walk_error(error):
        raise error

    for current, _directories, files in os.walk(path, topdown=False, followlinks=False, onerror=walk_error):
        for name in files:
            candidate = os.path.join(current, name)
            if stat.S_ISLNK(os.lstat(candidate).st_mode):
                continue
            descriptor = os.open(candidate, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            try:
                if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                    raise ValueError(f"Release file must be regular: {candidate}")
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
        descriptor = os.open(current, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


def _fsync_directory(path: str) -> None:
    """Flush directory metadata after an atomic replacement."""

    directory_descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory_descriptor)
    finally:
        os.close(directory_descriptor)

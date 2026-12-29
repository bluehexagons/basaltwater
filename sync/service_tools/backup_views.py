#!/usr/bin/env python3
"""Let the login user read the backups of its files.

Restore points are closed to the login user because copied files keep their
owner, who could change them. This service opens one backup at a time on a
read-only mount and passes that directory to the user's process. Files keep
their permissions there, and the user's own process does all reading and writing.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager, suppress
import ctypes
import json
import os
import pwd
import socket
import struct
import subprocess
import sys
import tempfile
import threading
from typing import Any

if __name__ == "__main__" and not __package__:
    sys.path.insert(0, "/opt/basaltwater")

from lib.backup_views import MAX_REQUEST, MIRROR
from lib.machine_state import load_setup_config
from lib.runtime_config import RuntimeConfig
from lib.setup_directories import directory_fd
from lib.task_utils import account_may, parse_backup_options, validate_configured_storage_mounts
from sync.service_tools.restore_points import restore_points

RUNTIME_DIRECTORY = "/run/basaltwater-backups"
MAX_CONNECTIONS = 4
IDLE_SECONDS = 60
REQUEST_SECONDS = 5
_MS_RDONLY, _MS_NOSUID, _MS_NODEV, _MS_NOEXEC, _MS_REMOUNT, _MS_BIND = 1, 2, 4, 8, 32, 4096
_MNT_DETACH = 2


def _mount_call(name: str, *arguments: object) -> None:
    if getattr(ctypes.CDLL(None, use_errno=True), name)(*arguments):
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))


@contextmanager
def read_only_view(directory: int) -> Iterator[int]:
    """Yield a descriptor of ``directory`` through which nobody can write.

    The mount must be attached and then unmounted before anyone receives it. A
    user could make a mount that was never attached writable again from a user
    namespace. The service has its own mount namespace, so other processes
    never see the mount.
    """
    target = tempfile.mkdtemp(dir=RUNTIME_DIRECTORY)
    try:
        path = target.encode()
        _mount_call("mount", f"/proc/self/fd/{directory}".encode(), path, None, _MS_BIND, None)
        try:
            _mount_call("mount", None, path, None, _MS_REMOUNT | _MS_BIND | _MS_RDONLY
                        | _MS_NOSUID | _MS_NODEV | _MS_NOEXEC, None)
            view = os.open(target, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        finally:
            _mount_call("umount2", path, _MNT_DETACH)
    finally:
        os.rmdir(target)
    try:
        if not os.fstatvfs(view).f_flag & os.ST_RDONLY:
            raise OSError("The backup could not be opened read-only")
        yield view
    finally:
        os.close(view)


def may_read_source(source: str, account: pwd.struct_passwd) -> bool:
    """Return whether the account can still reach what a backup copies.

    A copy leaves behind the directories above its source, which can be what
    kept other accounts out. A deleted source counts as reachable when the
    account can enter its parent, or owns the nearest directory that is left.
    """
    path, missing = source, 0
    while not os.path.isdir(path):
        path, missing = os.path.dirname(path), missing + 1
    if missing > 1 and os.stat(path).st_uid != account.pw_uid:
        return False
    return account_may("x", path, account.pw_uid)


def _backups(config: RuntimeConfig, account: pwd.struct_passwd, only: str | None = None) -> list[dict[str, Any]]:
    """Describe the configured backups that the account may read."""
    backups = []
    for source, destination, interval, *extra in config.backup_specs:
        source, destination = os.path.normpath(source), os.path.normpath(destination)
        if only not in {None, destination} or not may_read_source(source, account):
            continue
        options = parse_backup_options(extra)
        backup: dict[str, Any] = {
            "source": source, "destination": destination, "interval": interval,
            "keep": options.keep, "git": options.include_git, "copies": [],
        }
        try:
            validate_configured_storage_mounts(destination, config)
            with directory_fd(destination) as descriptor:
                backup["copies"] = restore_points(f"/proc/self/fd/{descriptor}") if options.keep else [MIRROR]
        except FileNotFoundError:
            backup["problem"] = "This directory does not exist. The first backup is not finished, or its disk is missing"
        except (OSError, ValueError, RuntimeError) as exc:
            backup["problem"] = str(exc)
        backups.append(backup)
    return backups


def _open(connection: socket.socket, message: dict, config: RuntimeConfig, account: pwd.struct_passwd) -> None:
    path, name = message["destination"], message["copy"]
    if not isinstance(path, str) or not any(name in backup["copies"] for backup in _backups(config, account, path)):
        raise ValueError("This backup is no longer available. List the backups again")
    with directory_fd(path if name == MIRROR else os.path.join(path, name)) as copy, read_only_view(copy) as view:
        socket.send_fds(connection, [b'{"ok":true}\n'], [view])


def handle(connection: socket.socket) -> None:
    """Answer one request from the login user or root."""
    connection.settimeout(REQUEST_SECONDS)
    try:
        _pid, uid, _gid = struct.unpack("3i", connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        saved = load_setup_config()
        if saved is None:
            raise ValueError("This machine has no saved setup")
        config = RuntimeConfig.from_dict(saved)
        if uid not in {0, pwd.getpwnam(config.username).pw_uid}:
            raise PermissionError(f"Only {config.username} can read these backups")
        with connection.makefile("rb") as stream:
            message = json.loads(stream.readline(MAX_REQUEST))
        account = pwd.getpwuid(uid)
        if message == {"action": "list"}:
            connection.sendall((json.dumps({"ok": True, "backups": _backups(config, account)}) + "\n").encode())
        elif (isinstance(message, dict) and set(message) == {"action", "destination", "copy"}
                and message["action"] == "open"):
            _open(connection, message, config, account)
        else:
            raise ValueError("Unsupported backup request")
    except (OSError, ValueError, RuntimeError, KeyError, subprocess.SubprocessError, RecursionError) as exc:
        print(f"Backup request failed: {exc}", file=sys.stderr)
        with suppress(OSError):
            connection.sendall((json.dumps({"ok": False, "error": str(exc)}) + "\n").encode())


def serve(listener: socket.socket) -> None:
    """Answer requests until none arrive for a while. The socket unit starts the next run."""
    slots = threading.BoundedSemaphore(MAX_CONNECTIONS)

    def answer(peer: socket.socket) -> None:
        try:
            with peer:
                handle(peer)
        finally:
            slots.release()

    listener.settimeout(IDLE_SECONDS)
    while True:
        try:
            connection, _address = listener.accept()
        except TimeoutError:
            break
        slots.acquire()
        threading.Thread(target=answer, args=(connection,)).start()


def main() -> None:
    if (os.geteuid() != 0 or os.environ.get("LISTEN_PID") != str(os.getpid())
            or os.environ.get("LISTEN_FDS") != "1"):
        raise SystemExit("Backup views require a root service with one systemd listener")
    with socket.socket(fileno=3) as listener:
        serve(listener)


if __name__ == "__main__":
    main()

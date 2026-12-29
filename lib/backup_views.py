"""Ask the root service for the backups that the current user may read."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import json
import os
import socket
from typing import Any

BACKUP_SOCKET = "/run/basaltwater-backups.sock"
MAX_REQUEST = 16 * 1024
MAX_REPLY = 4 * 1024 * 1024
# A mirror has no dated copies. Its one copy is the destination itself.
MIRROR = "mirror"
_TIMEOUT_SECONDS = 60


def _exchange(message: dict[str, str]) -> tuple[dict[str, Any], int | None]:
    with socket.socket(socket.AF_UNIX) as connection:
        connection.settimeout(_TIMEOUT_SECONDS)
        try:
            connection.connect(BACKUP_SOCKET)
        except (FileNotFoundError, ConnectionRefusedError):
            raise RuntimeError("This machine has no backup service. An administrator can add a backup with "
                               "'basaltw patch HOST --backup SOURCE DESTINATION INTERVAL keep=N'") from None
        connection.sendall((json.dumps(message) + "\n").encode())
        data, descriptors, _flags, _address = socket.recv_fds(connection, 64 * 1024, 1)
        view = descriptors[0] if descriptors else None
        try:
            if view is not None:
                os.set_inheritable(view, False)
            while data and not data.endswith(b"\n"):
                more = connection.recv(64 * 1024)
                data += more
                if not more or len(data) > MAX_REPLY:
                    break
            if not data.endswith(b"\n"):
                raise RuntimeError("The backup service gave no complete answer")
            reply = json.loads(data)
            if not reply["ok"]:
                raise RuntimeError(reply["error"])
        except BaseException:
            if view is not None:
                os.close(view)
            raise
        return reply, view


def list_backups() -> list[dict[str, Any]]:
    """Return the configured backups, each with the names of its copies, oldest first."""
    return _exchange({"action": "list"})[0]["backups"]


@contextmanager
def open_copy(destination: str, copy: str) -> Iterator[int]:
    """Yield a directory descriptor of one copy on a read-only mount."""
    _reply, view = _exchange({"action": "open", "destination": destination, "copy": copy})
    if view is None:
        raise RuntimeError("The backup service did not open the copy")
    try:
        yield view
    finally:
        os.close(view)

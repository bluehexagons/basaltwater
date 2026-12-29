"""Private client for the maintenance launcher's read-only process observer."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import json
import os
import socket
import struct
from typing import Literal


MAX_RESPONSE_BYTES = 1024 * 1024
CacheName = Literal["electron", "pip", "uv", "basaltwater-artifacts", "ms-playwright", "nvm-downloads", "browser-test-runs", "npx", "yarn"]
_CACHE_NAMES = ("electron", "pip", "uv", "basaltwater-artifacts", "ms-playwright", "nvm-downloads", "browser-test-runs", "npx", "yarn")
_observer: ContextVar[ProcessObserver | None] = ContextVar("cleanup_process_observer", default=None)


class ProcessObserver:
    """Consume fresh executable observations from the root parent, never a file."""

    def __init__(self, descriptor: int) -> None:
        if descriptor < 3:
            raise OSError("invalid process observer descriptor")
        self.failed = False
        self.socket = socket.socket(fileno=descriptor)
        try:
            self.socket.set_inheritable(False)
            if self.socket.family != socket.AF_UNIX or self.socket.type != socket.SOCK_STREAM:
                raise OSError("invalid process observer transport")
            pid, uid, _gid = struct.unpack("3i", self.socket.getsockopt(
                socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"),
            ))
            if uid != 0 or pid != os.getppid() or os.getuid() == 0 or os.getuid() != os.geteuid():
                raise OSError("process observer must be the privileged launcher parent")
            self.socket.settimeout(15)
        except BaseException:
            self.socket.close()
            raise

    def inspect(self, *, caches: bool = False) -> tuple[str, ...]:
        """Request a complete scan; malformed, oversized, or lost replies fail closed."""
        if self.failed:
            raise OSError("privileged process observation unavailable")
        try:
            self.socket.sendall(b"caches\n" if caches else b"inspect\n")
            chunks = bytearray()
            while not chunks.endswith(b"\n"):
                part = self.socket.recv(min(65536, MAX_RESPONSE_BYTES + 1 - len(chunks)))
                if not part:
                    raise OSError("process observer disconnected")
                chunks.extend(part)
                if len(chunks) > MAX_RESPONSE_BYTES:
                    raise OSError("process observer response exceeded its limit")
            response = json.loads(chunks)
            key = "active_caches" if caches else "executables"
            if not isinstance(response, dict) or set(response) != {key}:
                raise ValueError("incomplete process observation")
            values = response[key]
            if not isinstance(values, list) or any(not isinstance(value, str) for value in values):
                raise ValueError("invalid process observation")
            if caches:
                if any(name not in _CACHE_NAMES for name in values):
                    raise ValueError("invalid cache observation")
            elif any(not path.startswith("/") or "\0" in path for path in values):
                raise ValueError("invalid executable observation")
            return tuple(values)
        except (OSError, ValueError, RecursionError) as exc:
            # A delayed reply cannot establish freshness for another request.
            # Keep this failed client installed, so later policies also defer.
            self.failed = True
            self.socket.close()
            # Do not expose privileged reply bodies or process paths in logs.
            raise OSError("privileged process observation unavailable") from exc


@contextmanager
def use_process_observer(descriptor: int | None):
    """Scope the inherited channel to this maintenance run and close it afterward."""
    if descriptor is None:
        yield
        return
    observer = ProcessObserver(descriptor)
    token = _observer.set(observer)
    try:
        yield
    finally:
        _observer.reset(token)
        observer.socket.close()


def observed_executables(uid: int) -> tuple[str, ...] | None:
    """Return a fresh observation, or None when no launcher channel was installed."""
    observer = _observer.get()
    if observer is None:
        return None
    if uid != os.getuid():
        raise OSError("process observer account mismatch")
    return observer.inspect()


def observed_cache_in_use(cache: CacheName) -> bool | None:
    """Check a fixed cache scope for the current account, if managed."""
    observer = _observer.get()
    if observer is None:
        return None
    return cache in observer.inspect(caches=True)

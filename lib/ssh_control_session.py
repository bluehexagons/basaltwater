"""Private, operation-scoped OpenSSH connection reuse."""

from __future__ import annotations

import os
import stat
import subprocess
import sys
import tempfile
from threading import Lock
import time


# The foreground master is normally reaped by the controller. Bind it to the
# launching process as well, so even SIGKILL cannot leave a live control socket.
_START_MASTER = """
import ctypes
import os
import signal
import sys

PR_SET_PDEATHSIG = 1
if ctypes.CDLL(None).prctl(PR_SET_PDEATHSIG, signal.SIGTERM, 0, 0, 0) != 0:
    sys.exit(1)
if os.getppid() != int(sys.argv[1]):
    sys.exit(1)
os.execv(sys.argv[2], sys.argv[2:])
"""
_SSH_ENV = {"PATH": "/usr/bin:/bin", "LANG": "C", "LC_ALL": "C"}
_START_ERRORS = (
    ((b"Host key verification failed", b"REMOTE HOST IDENTIFICATION HAS CHANGED"),
     "Host-key verification failed. Check the verified pin in the active workspace."),
    ((b"incorrect passphrase supplied", b"UNPROTECTED PRIVATE KEY FILE", b"error in libcrypto"),
     "OpenSSH could not load the selected private key. Check that it can be used in batch mode."),
    ((b"Permission denied (publickey",),
     "Public-key authentication failed. Check the selected key and the SSH service log for this account."),
    ((b"Connection refused",), "The destination refused the TCP connection."),
    ((b"Connection timed out", b"Operation timed out", b"Timeout during banner exchange"),
     "The SSH connection timed out."),
    ((b"No route to host", b"Network is unreachable", b"Could not resolve hostname"),
     "The destination is unreachable. Check the address and network route."),
    ((b"Unable to negotiate with",), "OpenSSH could not negotiate compatible SSH algorithms."),
    ((b"Connection closed by", b"Connection reset by", b"kex_exchange_identification:"),
     "The connection closed during SSH startup. Check the destination's SSH service log."),
)


class SSHControlError(ValueError):
    """A shared SSH connection failed before a channel could open."""


class SSHControlSession:
    """Own one authenticated connection with no network fallback for channels."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._directory: tempfile.TemporaryDirectory[str] | None = None
        self._process: subprocess.Popen[bytes] | None = None
        self._stderr_fd: int | None = None
        self._destination: str | None = None
        self._closed = False

    def __enter__(self) -> SSHControlSession:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def command(self, options: list[str], destination: str, *, deadline: float) -> list[str]:
        """Start the master if needed, then return argv for a new session channel."""
        with self._lock:
            if self._closed:
                raise ValueError("SSH connection scope is closed")
            if self._process is None:
                # OpenSSH creates a temporary listener name before publishing the
                # socket. Use a short path even with a deep workspace or TMPDIR.
                self._directory = tempfile.TemporaryDirectory(prefix="bw-ssh-", dir="/tmp")
                self._destination = destination
                path = os.path.join(self._directory.name, "control")
                try:
                    self._start(options, destination, path, deadline)
                except BaseException:
                    self._close()
                    raise
            if self._destination != destination:
                raise ValueError("SSH connection scope is bound to a different destination")
            if self._process.poll() is not None:
                raise SSHControlError(f"The SSH connection to {destination} closed during setup")
            path = os.path.join(self._directory.name, "control")
            # OpenSSH normally attempts a fresh connection if a mux socket is
            # gone. The local failing proxy makes that path fail without dialing.
            return [
                options[0], "-S", path, "-o", "ProxyCommand=/bin/false",
                *options[1:], destination,
            ]

    def _start(self, options: list[str], destination: str, path: str, deadline: float) -> None:
        # Keep a bounded startup sample in memory. A full pipe must never
        # block the master, including after startup when nobody reads it.
        self._stderr_fd, stderr_writer = os.pipe2(os.O_NONBLOCK | os.O_CLOEXEC)
        try:
            self._process = subprocess.Popen(
                [
                    sys.executable, "-I", "-S", "-c", _START_MASTER, str(os.getpid()),
                    options[0], "-S", path, "-N", "-o", "ControlMaster=yes", "-o", "ControlPersist=no",
                    "-o", "ServerAliveInterval=30", "-o", "ServerAliveCountMax=3",
                    *options[1:], destination,
                ],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=stderr_writer,
                start_new_session=True, cwd="/", umask=0o077, env=_SSH_ENV,
            )
        except OSError:
            raise SSHControlError(f"Could not launch the local SSH client for {destination}") from None
        finally:
            os.close(stderr_writer)
        while (returncode := self._process.poll()) is None and (remaining := deadline - time.monotonic()) > 0:
            try:
                if stat.S_ISSOCK(os.lstat(path).st_mode):
                    return
            except FileNotFoundError:
                pass
            time.sleep(min(0.02, remaining))
        try:
            stderr = os.read(self._stderr_fd, 64 * 1024)
        except BlockingIOError:
            stderr = b""
        # OpenSSH stderr can contain remote input. Only display fixed messages.
        reason = (
            "The SSH connection timed out." if returncode is None
            else "OpenSSH exited before the connection was ready. Check the destination's SSH service log."
        )
        reason = next((message for markers, message in _START_ERRORS
                       if any(marker in stderr for marker in markers)), reason)
        raise SSHControlError(f"Could not open a verified SSH connection to {destination}. {reason}")

    def _close(self) -> None:
        self._closed = True
        try:
            if self._process is not None and self._process.poll() is None:
                self._process.terminate()
                try:
                    self._process.wait(timeout=0.25)
                except subprocess.TimeoutExpired:
                    self._process.kill()
                    try:
                        self._process.wait(timeout=0.25)
                    except subprocess.TimeoutExpired:
                        pass
        finally:
            try:
                if self._stderr_fd is not None:
                    os.close(self._stderr_fd)
            finally:
                if self._directory is not None:
                    self._directory.cleanup()

    def close(self) -> None:
        with self._lock:
            if not self._closed:
                self._close()

"""Private, operation-scoped OpenSSH connection reuse."""

from __future__ import annotations

import os
from pathlib import Path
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
_KNOWN_HOSTS_OPTION = "UserKnownHostsFile="
_PASSPHRASE_REQUIRED = b"incorrect passphrase supplied"
_START_ERRORS = (
    ((b"Host key verification failed", b"REMOTE HOST IDENTIFICATION HAS CHANGED"),
     "Host-key verification failed. Check the verified pin in the active workspace."),
    ((_PASSPHRASE_REQUIRED, b"UNPROTECTED PRIVATE KEY FILE", b"error in libcrypto"),
     "OpenSSH could not load the selected private key. Check that it can be used in batch mode."),
    ((b"agent refused operation",),
     "The local SSH agent refused to sign with the selected key. Check its confirmation or destination restrictions."),
    ((b"Permission denied (publickey",),
     "Public-key authentication failed. Check enrollment and the SSH service log for this account."),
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

    def __init__(self, *, enrolled_public_key: str | None = None) -> None:
        self._lock = Lock()
        self._enrolled_public_key = enrolled_public_key
        self._credential_aliases: tuple[Path, Path] | None = None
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
            options = self._use_credential_aliases(options)
            # OpenSSH normally attempts a fresh connection if a mux socket is
            # gone. The local failing proxy makes that path fail without dialing.
            return [
                options[0], "-S", path, "-o", "ProxyCommand=/bin/false",
                *options[1:], destination,
            ]

    def _start(self, options: list[str], destination: str, path: str, deadline: float) -> None:
        try:
            options, environment = self._authentication_options(options, Path(path).parent, deadline)
        except SSHControlError as exc:
            raise SSHControlError(f"Could not prepare SSH authentication for {destination}. {exc}") from None
        except OSError:
            raise SSHControlError(f"Could not prepare local SSH identity files for {destination}.") from None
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
                start_new_session=True, cwd="/", umask=0o077, env=environment,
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

    def _authentication_options(self, options: list[str], directory: Path,
                                deadline: float) -> tuple[list[str], dict[str, str]]:
        """Select a local signer for the enrolled key before starting SSH."""
        key = self._enrolled_public_key
        if key is None:
            return options, _SSH_ENV

        identity = options.index("-i") + 1
        timeout = min(2.0, deadline - time.monotonic())
        if timeout <= 0:
            raise SSHControlError("The SSH connection timed out before key verification.")
        try:
            result = subprocess.run(
                ["/usr/bin/ssh-keygen", "-y", "-P", "", "-f", options[identity]],
                stdin=subprocess.DEVNULL, capture_output=True, env=_SSH_ENV, timeout=timeout,
            )
        except (OSError, subprocess.TimeoutExpired):
            raise SSHControlError("Could not verify the selected private key with local ssh-keygen.") from None

        selected = key.encode("ascii").split(b" ")
        public_file = directory / "identity.pub"
        agent_environment = None
        if result.returncode == 0:
            if result.stdout.split(None, 2)[:2] != selected:
                raise SSHControlError("The selected private key does not match the enrolled .pub key.")
            # Keep the enrolled companion next to the private file alias. If
            # the private file changes, OpenSSH still checks the enrolled key.
            private_file = directory / "identity"
            private_file.symlink_to(options[identity])
            identity_file = private_file
        elif _PASSPHRASE_REQUIRED in result.stderr:
            agent_environment = self._enrolled_agent(selected, deadline)
            if agent_environment is None:
                raise SSHControlError(
                    "The selected private key requires a passphrase. Load it with ssh-add in this controller session."
                )
            # The public file is the sole identity offered by OpenSSH when
            # signing with the agent. The agent is never forwarded.
            identity_file = public_file
        else:
            raise SSHControlError("OpenSSH could not read the selected private key. Check its format and permissions.")

        public_file.write_text(key + "\n", encoding="ascii")
        # OpenSSH parses UserKnownHostsFile as a list with token expansion.
        # A private alias keeps the selected path literal, even with spaces.
        pins_option = next(option for option in options if option.startswith(_KNOWN_HOSTS_OPTION))
        pins_file = directory / "known_hosts"
        pins_file.symlink_to(pins_option.removeprefix(_KNOWN_HOSTS_OPTION))
        self._credential_aliases = identity_file, pins_file
        options = self._use_credential_aliases(options)
        if agent_environment is not None:
            options[options.index("IdentityAgent=none")] = "IdentityAgent=SSH_AUTH_SOCK"
        return options, agent_environment or _SSH_ENV

    def _use_credential_aliases(self, options: list[str]) -> list[str]:
        if self._credential_aliases is None:
            return options
        identity, pins = self._credential_aliases
        options = options.copy()
        options[options.index("-i") + 1] = str(identity)
        pins_option = next(index for index, option in enumerate(options) if option.startswith(_KNOWN_HOSTS_OPTION))
        options[pins_option] = _KNOWN_HOSTS_OPTION + str(pins)
        return options

    @staticmethod
    def _enrolled_agent(selected: list[bytes], deadline: float) -> dict[str, str] | None:
        agent_socket = os.environ.get("SSH_AUTH_SOCK", "")
        timeout = min(2.0, deadline - time.monotonic())
        if not os.path.isabs(agent_socket) or timeout <= 0:
            return None
        environment = {**_SSH_ENV, "SSH_AUTH_SOCK": agent_socket}
        try:
            info = os.stat(agent_socket)
            if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.geteuid():
                return None
            result = subprocess.run(
                ["/usr/bin/ssh-add", "-L"], stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=environment, timeout=timeout,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        if result.returncode or not any(line.split(None, 2)[:2] == selected for line in result.stdout.splitlines()):
            return None
        return environment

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

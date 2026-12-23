"""Short-lived native login sessions with allowlisted, secret-free views."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
import json
import os
from pathlib import Path
import pty
import re
import selectors
import shutil
import signal
import stat
import subprocess
import termios
import threading
import time
from typing import BinaryIO
import urllib.parse

from lib.atomic_io import write_text_atomic
from lib.publishing.workflow import Publishing, provider
from lib.publishing.store import file_lock, now, private_directory, private_file
from lib.setup_directories import directory_fd
from lib.streamed_process import run_captured
from lib.validators import validate_steam_account_name

_STEAM_STATE_DIRECTORIES = ("Steam", ".local/share/Steam", ".local/share/basaltwater/steamcmd")
_STEAM_SESSION_NAMES = ("config.vdf", "loginusers.vdf")
_STEAM_CONFIG_LIMIT = 1024 * 1024
_STEAM_CONNECT_CACHE = re.compile(rb'(?mi)^[ \t]*"ConnectCache"\s*\{\s*"[^"\r\n]+"[ \t]+"[^"\r\n]+"')


def environment(home: Path, *, login: bool = False) -> dict[str, str]:
    # Do not inherit API keys, proxy credentials, loader hooks, or shell config.
    env = {"HOME": str(home), "PATH": f"{home}/.local/bin:/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8",
           "XDG_CONFIG_HOME": str(home / ".config"), "XDG_DATA_HOME": str(home / ".local/share"),
           "TERM": "dumb", "BUTLER_MANUAL_OAUTH": "1"}
    if not login:
        env["CI"] = "1"
    return env


def butler_api_key(value: str) -> str:
    key = value.strip()
    if not re.fullmatch(r"[A-Za-z0-9._~+/-]{1,512}={0,2}", key):
        raise ValueError("Invalid itch.io API key")
    return key


def executable(service: str, home: Path) -> str:
    binary = shutil.which(provider(service), path=environment(home)["PATH"])
    if not binary:
        raise RuntimeError("Publishing tool is not installed")
    # SteamCMD derives its installation root and native binary name from $0.
    # Resolve legacy symlink launchers that directly pointed to steamcmd.sh.
    return str(Path(binary).resolve(strict=True))


@contextmanager
def _steam_config_file(path: Path, *, make_private: bool = False) -> Iterator[tuple[BinaryIO, int] | None]:
    with ExitStack() as opened:
        try:
            parent = opened.enter_context(directory_fd(str(path.parent)))
            fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        except FileNotFoundError:
            yield None
            return
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
                raise ValueError("SteamCMD credentials must be owned regular files without links")
            if info.st_mode & 0o077:
                if not make_private:
                    raise ValueError("SteamCMD credentials must be private")
                os.fchmod(stream.fileno(), 0o600)
            yield stream, parent


def native_session_present(service: str, home: Path) -> bool:
    if service == "butler":
        path = home / ".config/itch/butler_creds"
        if any(item.is_symlink() for item in (*path.parents, path)):
            raise ValueError("Linked native state")
        private_file(path)
        return path.is_file()
    present = False
    for directory in _STEAM_STATE_DIRECTORIES:
        with _steam_config_file(home / directory / "config/config.vdf") as opened:
            if opened is None:
                continue
            stream, _ = opened
            content = stream.read(_STEAM_CONFIG_LIMIT + 1)
            if len(content) > _STEAM_CONFIG_LIMIT:
                raise ValueError("SteamCMD configuration exceeds the inspection limit")
            # A clean SteamCMD bootstrap creates config.vdf before any login.
            present |= bool(_STEAM_CONNECT_CACHE.search(content))
    return present


def credential_paths(service: str, home: Path) -> Path:
    if service == "butler":
        # The panel's umask permits group writes. Create the shared config
        # parent explicitly because mkdir(parents=True) only sets the leaf mode.
        with directory_fd(str(home)) as directory:
            try:
                os.mkdir(".config", mode=0o700, dir_fd=directory)
            except FileExistsError:
                pass
        path = private_directory(home / ".config/itch") / "butler_creds"
        private_file(path)
        return path
    for location in _STEAM_STATE_DIRECTORIES:
        directory = home / location
        for path in (directory, directory / "config", directory / "logs"):
            try:
                with directory_fd(str(path)) as fd:
                    info = os.fstat(fd)
                    if info.st_uid != os.getuid():
                        raise ValueError("SteamCMD state directories must belong to the publishing account")
                    if info.st_mode & 0o077:
                        os.fchmod(fd, 0o700)
            except FileNotFoundError:
                continue
        for name in _STEAM_SESSION_NAMES:
            with _steam_config_file(directory / "config" / name, make_private=True):
                pass
    return home / _STEAM_STATE_DIRECTORIES[0]


def login_view(output: str, service: str) -> dict:
    """Never return arbitrary native output, even error messages."""
    if service == "butler":
        match = re.search(r"https://itch\.io/user/oauth\?[^\s\"<>]+(?=\s)", output)
        if match:
            return {"challenge": "redirect", "link": match[0], "message": "Authorize Butler in the itch.io tab, then return here."}
        return {"challenge": "waiting", "message": "Waiting for Butler to provide the authorization link."}
    lower = output.lower()
    if "password:" in lower or "enter password" in lower:
        return {"challenge": "password", "message": "Enter your Steam account password."}
    if any(text in lower for text in ("steam guard code", "two-factor code", "authenticator code", "enter the current code")):
        return {"challenge": "guard", "message": "Enter the current Steam Guard code."}
    if "waiting for confirmation" in lower or "confirm the login" in lower:
        return {"challenge": "waiting", "message": "Approve the Steam login in your authenticator."}
    return {"challenge": "waiting", "message": "Login is running. Unexpected prompts require a VM terminal; this session expires in 15 minutes."}


class PublishingAuth:
    """Credentials go straight to the native PTY; only status is persisted."""

    def __init__(self, publishing: Publishing):
        self.publishing = publishing
        self._sessions: dict[str, dict] = {}
        self._lock = threading.Lock()

    def views(self) -> list[dict]:
        with self._lock:
            return [{key: value for key, value in session.items() if key in {"id", "provider", "state", "challenge", "message", "link", "started"}}
                    for session in self._sessions.values()]

    def begin(self, service: str, username: str = "") -> str:
        service = provider(service)
        if os.geteuid() == 0:
            raise RuntimeError("Logins require a non-root publishing account")
        if service == "steamcmd":
            if not validate_steam_account_name(username):
                raise ValueError("Invalid Steam account name")
        root = private_directory(self.publishing.store.root)
        lease = file_lock(root / (service + ".lock"))
        lease_fd = lease.__enter__()
        session_id = self.publishing.store.new_id()
        master = slave = None
        try:
            native = credential_paths(service, self.publishing.home)
            binary = executable(service, self.publishing.home)
            master, slave = pty.openpty()
            attributes = termios.tcgetattr(slave)
            attributes[3] &= ~(termios.ECHO | termios.ECHONL)
            termios.tcsetattr(slave, termios.TCSANOW, attributes)
            command = [binary, "-i", str(native), "login"] if service == "butler" else [binary, "+login", username, "+quit"]
            process = subprocess.Popen(command, stdin=slave, stdout=slave, stderr=slave,
                                       start_new_session=True, cwd=str(self.publishing.home),
                                       env=environment(self.publishing.home, login=True), umask=0o077, pass_fds=(lease_fd,))
            os.close(slave)
        except BaseException:
            for descriptor in (master, slave):
                if descriptor is not None:
                    os.close(descriptor)
            lease.__exit__(None, None, None)
            raise
        session = {"id": session_id, "provider": service, "username": username, "state": "running", "started": now(),
                   "master": master, "process": process, "challenge": "waiting", "message": "Starting native login"}
        with self._lock:
            self._sessions = {key: value for key, value in self._sessions.items() if value["state"] == "running"}
            self._sessions[session_id] = session
        threading.Thread(target=self._run, args=(session, lease), daemon=True, name="publishing-login").start()
        return session_id

    def respond(self, session_id: str, challenge: str, value: str) -> None:
        if not isinstance(value, str) or not 1 <= len(value) <= 8192 or any(ord(c) < 32 or ord(c) == 127 for c in value):
            raise ValueError("Login response must be a single line")
        with self._lock:
            session = self._sessions.get(session_id)
            if (not session or session["state"] != "running" or session["challenge"] != challenge
                    or challenge not in {"password", "guard", "redirect"}):
                raise ValueError("Login is not waiting for this input")
            if challenge == "redirect":
                url = urllib.parse.urlsplit(value.strip())
                if (url.scheme != "http" or url.netloc != "127.0.0.1:226" or url.path != "/oauth/callback"
                        or url.query or not url.fragment):
                    raise ValueError("Paste the native itch.io localhost callback URL")
            os.write(session["master"], value.encode() + b"\n")
            session.update(challenge="waiting", message="Response submitted to native login")
            session.pop("link", None)

    def cancel(self, session_id: str) -> None:
        with self._lock:
            session = self._sessions.get(session_id)
            if not session or session["state"] != "running":
                raise ValueError("Login is not running")
            self._kill(session["process"])

    @staticmethod
    def _kill(process) -> None:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    def finish_login(self, service: str, username: str, exit_code: int) -> bool:
        """Record the local result while the caller still holds the provider lease."""
        credential_paths(service, self.publishing.home)
        saved = exit_code == 0 and native_session_present(service, self.publishing.home)
        with self.publishing.store.transaction() as db:
            self.publishing.store.put(db, "accounts", {"id": service, "state": "present-unverified" if saved else "needs-login",
                "username": username, "observed_at": now()})
        return saved

    def save_butler_key(self, value: str) -> None:
        """Validate a candidate through Butler before replacing its saved identity."""
        if os.geteuid() == 0:
            raise RuntimeError("Logins require a non-root publishing account")
        key = butler_api_key(value)
        root = private_directory(self.publishing.store.root)
        home = self.publishing.home
        with file_lock(root / "butler.lock"):
            native = credential_paths("butler", home)
            binary = executable("butler", home)
            # Butler gives this child-only override priority over its saved identity.
            result = run_captured([binary, "--json", "login"], timeout=15, max_bytes=32 * 1024,
                                  cwd=str(home), env={**environment(home), "BUTLER_API_KEY": key}, capture_stderr=False)
            result.check_returncode()
            messages = (json.loads(line) for line in result.stdout.splitlines() if line.lstrip().startswith("{"))
            if not any(message.get("type") == "result" and message.get("value") == {"status": "success"}
                       for message in messages):
                raise ValueError("Butler did not confirm the itch.io API key")
            write_text_atomic(str(native), key)
            self.finish_login("butler", "", 0)
            with self._lock:
                self._sessions = {session_id: session for session_id, session in self._sessions.items()
                                  if session["provider"] != "butler"}

    def _run(self, session: dict, lease) -> None:
        output = ""
        started = time.monotonic()
        process = session["process"]
        success = False
        exit_code = None
        message = "Native login could not finish; check the VM terminal and file permissions."
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(session["master"], selectors.EVENT_READ)
                while process.poll() is None and time.monotonic() - started < 900:
                    for key, _ in selector.select(timeout=0.25):
                        try:
                            chunk = os.read(key.fd, 4096)
                        except OSError:
                            chunk = b""
                        if not chunk:
                            continue
                        output = (output + chunk.decode("utf-8", errors="replace"))[-16384:]
                        view = login_view(output, session["provider"])
                        with self._lock:
                            if view["challenge"] != "waiting" or session["challenge"] == "waiting":
                                session.update(view)
                        # Keep the active prompt across informational output.
                        if view["challenge"] != "waiting":
                            output = ""
            if process.poll() is None:
                self._kill(process)
            exit_code = process.wait(timeout=5)
            success = self.finish_login(session["provider"], session["username"], exit_code)
            message = ("Native login command finished with local session files present; provider acceptance remains unverified."
                       if success else "Login failed, expired or saved no local session. Retry or use the VM terminal.")
        except Exception:
            success = False
        finally:
            with self._lock:
                session.update(challenge="waiting", message="Finishing native sign-in")
                session.pop("link", None)
            try:
                if exit_code is None:
                    self._kill(process)
                    process.wait(timeout=5)
            finally:
                with self._lock:
                    try:
                        os.close(session["master"])
                    finally:
                        # The panel can offer a retry as soon as it sees the
                        # terminal state. Release the provider first.
                        lease.__exit__(None, None, None)
                        session.update(state="complete" if success else "failed", challenge="none", message=message)
                        session.pop("link", None)

    def close(self) -> None:
        with self._lock:
            for session in self._sessions.values():
                if session["state"] == "running":
                    self._kill(session["process"])

    def logout(self, service: str) -> None:
        service = provider(service)
        root = private_directory(self.publishing.store.root)
        with file_lock(root / (service + ".lock")):
            native = credential_paths(service, self.publishing.home)
            if service == "butler":
                native.unlink(missing_ok=True)
            else:
                for directory in _STEAM_STATE_DIRECTORIES:
                    for name in _STEAM_SESSION_NAMES:
                        with _steam_config_file(self.publishing.home / directory / "config" / name) as opened:
                            if opened is not None:
                                os.unlink(name, dir_fd=opened[1])
                (root / "steam-api.key").unlink(missing_ok=True)
            with self.publishing.store.transaction() as db:
                self.publishing.store.put(db, "accounts", {"id": service, "state": "needs-login", "observed_at": now()})
                for job in self.publishing.store.records(db, "jobs"):
                    if job.get("source") == "github":
                        continue
                    project = self.publishing.store.get(db, "projects", job["project"])
                    if project["provider"] == service:
                        self.publishing._stop_job(db, job, "paused")

"""GitHub CLI access for the VM's setup account."""

from __future__ import annotations

from collections.abc import Callable
import json
import os
from pathlib import Path
import re
import selectors
import shutil
import signal
import stat
import subprocess
import threading
import time

from lib.remote_utils import _terminate_timed_out_process
from lib.streamed_process import run_captured
from lib.validation import validate_github_runner_repository


_DEVICE_CODE = re.compile(
    rb"! (?:First copy your one-time code: ([A-Z0-9]{4}-[A-Z0-9]{4})"
    rb"|One-time code \(([A-Z0-9]{4}-[A-Z0-9]{4})\) copied to clipboard)\r?"
)
_LOGIN_SECONDS = 15 * 60
ACTIVE_LOGIN = frozenset({"waiting", "authorize", "cancelling", "verifying"})


def environment(home: Path) -> dict[str, str]:
    """Use saved account credentials without inheriting any token overrides."""
    env = {
        "HOME": str(home), "PATH": f"{home}/.local/bin:/usr/local/bin:/usr/bin:/bin",
        "LANG": "C.UTF-8", "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_DATA_HOME": str(home / ".local/share"), "TERM": "dumb",
        "GH_PROMPT_DISABLED": "1", "NO_COLOR": "1",
    }
    runtime = Path(f"/run/user/{os.geteuid()}")
    bus = runtime / "bus"
    try:
        info = bus.lstat()
        if stat.S_ISSOCK(info.st_mode) and info.st_uid == os.geteuid():
            env.update(XDG_RUNTIME_DIR=str(runtime), DBUS_SESSION_BUS_ADDRESS=f"unix:path={bus}")
    except OSError:
        pass
    return env


def repositories(home: Path) -> list[dict[str, str | bool]]:
    env = environment(home)
    gh = shutil.which("gh", path=env["PATH"])
    if not gh:
        raise RuntimeError("Install GitHub CLI to browse repositories.")
    command = [gh, "api", "--hostname", "github.com", "--paginate", "user/repos?per_page=100&sort=pushed",
               "--jq", ".[] | {name: .full_name, private}"]
    try:
        result = run_captured(command, timeout=25, max_bytes=4 * 1024 * 1024, cwd=str(home), env=env)
    except (OSError, subprocess.SubprocessError):
        raise RuntimeError("GitHub did not return the repository list. Try again or enter a repository URL.") from None
    if result.returncode:
        raise RuntimeError("Could not list repositories. Check the VM’s GitHub sign-in, then try again.")
    found: dict[str, dict[str, str | bool]] = {}
    try:
        for line in result.stdout.splitlines():
            row = json.loads(line)
            if not isinstance(row, dict) or type(row.get("private")) is not bool:
                continue
            try:
                name = validate_github_runner_repository(row.get("name"))
            except ValueError:
                continue
            found.setdefault(name.lower(), {"name": name, "private": row["private"]})
    except ValueError:
        raise RuntimeError("GitHub returned an unreadable repository list. Try again or enter a repository URL.") from None
    return list(found.values())


def repository_info(home: Path, repository: str) -> dict[str, str | bool | int]:
    """Read the repository's identity using the VM account's GitHub CLI login."""
    name = validate_github_runner_repository(repository)
    env = environment(home)
    gh = shutil.which("gh", path=env["PATH"])
    if not gh:
        raise RuntimeError("GitHub CLI is unavailable")
    command = [gh, "api", "--hostname", "github.com", "repos/" + name,
               "--jq", "{id, name: .full_name, private}"]
    try:
        response = run_captured(command, timeout=12, max_bytes=8192, cwd=str(home), env=env)
        response.check_returncode()
        row = json.loads(response.stdout)
        if (not isinstance(row, dict) or type(row.get("id")) is not int or not 0 < row["id"] < 2**63
                or type(row.get("private")) is not bool):
            raise ValueError
        return {"id": row["id"], "name": validate_github_runner_repository(row.get("name")),
                "private": row["private"]}
    except (OSError, ValueError, subprocess.SubprocessError):
        raise RuntimeError("GitHub repository details are unavailable") from None


class GitHubLogin:
    """One device sign-in or check at a time for the setup account."""

    def __init__(self, home: Path, verify: Callable[[], tuple[str, str]]) -> None:
        self.home = home
        self._verify = verify
        self._lock = threading.Lock()
        self._process: subprocess.Popen | None = None
        self._state = "idle"
        self._detail = ""

    def snapshot(self) -> tuple[str, str]:
        with self._lock:
            return self._state, self._detail

    def start(self) -> None:
        env = environment(self.home)
        gh = shutil.which("gh", path=env["PATH"])
        if not gh:
            raise RuntimeError("Install GitHub CLI before signing in")
        with self._lock:
            if self._state in ACTIVE_LOGIN:
                return
            # The operator opens GitHub on their own device, never on the VM.
            env["GH_BROWSER"] = "/usr/bin/false"
            process = subprocess.Popen(
                [gh, "auth", "login", "--hostname", "github.com", "--web"],
                cwd=self.home, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, start_new_session=True, umask=0o077,
            )
            self._process = process
            self._state, self._detail = "waiting", ""
            threading.Thread(target=self._finish, args=(process,), daemon=True).start()

    def check(self) -> None:
        with self._lock:
            if self._state in ACTIVE_LOGIN:
                return
            self._state, self._detail = "verifying", ""
            threading.Thread(target=self._check, daemon=True).start()

    def _check(self) -> None:
        state, detail = "unavailable", ""
        try:
            state, detail = self._verify()
        finally:
            with self._lock:
                self._state, self._detail = state, detail

    def cancel(self) -> None:
        with self._lock:
            if self._process is not None and self._state in {"waiting", "authorize"}:
                self._state, self._detail = "cancelling", ""
                try:
                    os.killpg(self._process.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass

    def reset(self) -> None:
        with self._lock:
            if self._state not in ACTIVE_LOGIN:
                self._state, self._detail = "idle", ""

    def _finish(self, process: subprocess.Popen) -> None:
        deadline = time.monotonic() + _LOGIN_SECONDS
        state = "failed"
        try:
            pending = b""
            with process.stdout as output, selectors.DefaultSelector() as selector:
                selector.register(output, selectors.EVENT_READ)
                while time.monotonic() < deadline:
                    with self._lock:
                        if self._state == "cancelling":
                            break
                    if not selector.select(min(1, max(0, deadline - time.monotonic()))):
                        continue
                    chunk = os.read(output.fileno(), 4096)
                    if not chunk or time.monotonic() >= deadline:
                        break
                    lines = (pending + chunk).split(b"\n")
                    pending = lines.pop()[-128:]
                    for line in lines:
                        if match := _DEVICE_CODE.fullmatch(line):
                            with self._lock:
                                if self._state == "waiting":
                                    self._state, self._detail = "authorize", (match[1] or match[2]).decode("ascii")
                with self._lock:
                    timeout = 1 if self._state == "cancelling" else max(0, deadline - time.monotonic())
                if process.wait(timeout=timeout) == 0:
                    state = "verifying"
        except subprocess.TimeoutExpired:
            state = "expired"
            _terminate_timed_out_process(process)
        except OSError:
            _terminate_timed_out_process(process)
        finally:
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass
            with self._lock:
                if self._state == "cancelling":
                    state = "cancelled"
                self._state, self._detail = state, ""
                self._process = None
            if state == "verifying":
                self._check()

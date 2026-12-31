"""Run the live_checks a project declares, by hand or on a schedule.

Scheduled runs use their own copy of each repository, so unpushed work in a
checkout cannot change what is checked. The setup account selects the
repositories, because a check runs that repository's code. "auto" selects the
checkouts on this machine that belong to its own GitHub login.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import time
from typing import Any
from urllib.parse import urlsplit

from lib.atomic_io import read_json_file, write_json_atomic
from lib.command_display import redacted_git_url
from lib.command_results import command_error
from lib.diagnostic_redaction import redact_diagnostic_text
from lib.github_api import run_github_git
from lib.project_manifest import MANIFEST_FILENAME, LiveCheck, load_manifest
from lib.setup_directories import directory_fd
from lib.streamed_process import run_streamed

EVIDENCE_VARIABLE = "BASALTWATER_EVIDENCE_DIR"
# A deployment or restart can interrupt a service. Look again before reporting.
CONFIRM_SECONDS = 90
REMIND_SECONDS = 24 * 3600
# A copy this old no longer says much about the project's current checks.
STALE_SECONDS = 24 * 3600
# Timer jitter must not push a check to the following tick.
EARLY_SECONDS = 5 * 60
GIT_SECONDS = 10 * 60
LOG_CHUNKS = 400
MESSAGE_CHARACTERS = 300
_COPY = "refs/basaltwater/live-checks"
AUTO = "auto"
# Its own state entry reports a failed search like a failed check.
DETECTION = "Project detection"
_GITHUB_ORIGIN = re.compile(
    r"(?:https://(?:[^/@]*@)?github\.com/|(?:ssh://)?git@github\.com[:/])([A-Za-z0-9-]+)/([A-Za-z0-9._-]+?)(?:\.git)?/?")

Notifier = Callable[..., bool]


def default_root() -> Path:
    return Path.home() / ".local/state/basaltwater/live-checks"


def repository_slug(url: str) -> str:
    parts = urlsplit(url)
    name = f"{parts.netloc}{parts.path.rstrip('/').removesuffix('.git')}".lower()
    return re.sub(r"[^a-z0-9._-]+", "-", name).strip("-.")


def repository_name(url: str) -> str:
    return url.rstrip("/").removesuffix(".git").rsplit("/", 1)[-1]


def _read(command: list[str], runner) -> str:
    result = runner(command, check=False, capture_output=True, text=True, errors="replace", timeout=60)
    return result.stdout.strip() if result.returncode == 0 else ""


def _declares_scheduled_checks(checkout: Path, runner) -> bool:
    """Read the default branch as last fetched or pushed, so local edits do not count."""
    for branch in ("HEAD", "main", "master"):
        text = _read(["git", "-C", str(checkout), "cat-file", "blob",
                      f"refs/remotes/origin/{branch}:{MANIFEST_FILENAME}"], runner)
        if text:
            break
    try:
        checks = json.loads(text)["live_checks"]
        return any(check.get("every") for check in checks.values())
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        return False


def detect_repositories(workspace: Path, runner=subprocess.run) -> tuple[list[str], list[str]]:
    """Return this login's checked out projects with scheduled checks, and those of other owners.

    A checkout alone is no reason to run code unattended, so another owner's
    project has to be selected by its URL.
    """
    if not workspace.is_dir():
        raise RuntimeError(f"{workspace} is not a directory")
    login = _read(["gh", "config", "get", "user", "--host", "github.com"], runner).lower()
    if not login:
        raise RuntimeError("No GitHub login shows which projects are yours. Run gh auth login")
    found: dict[str, tuple[str, bool]] = {}
    for checkout in sorted(workspace.iterdir()):
        if not (checkout / ".git").exists():
            continue
        origin = _read(["git", "-C", str(checkout), "config", "--get", "remote.origin.url"], runner)
        match = _GITHUB_ORIGIN.fullmatch(origin)
        url = f"https://github.com/{match[1]}/{match[2]}.git" if match else redacted_git_url(origin)
        # Clones and worktrees of one project can be at different commits.
        slug = repository_slug(url)
        if origin and slug not in found and _declares_scheduled_checks(checkout, runner):
            found[slug] = url, bool(match) and match[1].lower() == login
    return [url for url, own in found.values() if own], [url for url, own in found.values() if not own]


def run_check(root: Path, check: LiveCheck, env: dict[str, str], output: Callable[[str], None]) -> tuple[str, str]:
    """Return passed, failed, timeout or error with a short explanation."""
    step = check.step
    cwd = str(root / step.directory)
    try:
        with directory_fd(cwd):
            code = run_streamed(step.argv, timeout=check.timeout, cwd=cwd, env={**env, **step.env},
                                on_output=output, cleanup_group_on_exit=True)
    except TimeoutError:
        return "timeout", f"No result within {check.timeout} seconds"
    except (OSError, ValueError) as exc:
        return "error", f"Could not start: {exc}"
    return ("failed", f"Exited with status {code}") if code else ("passed", "")


def check_environment(project: Path) -> tuple[dict[str, str], str]:
    """Find the tools an interactive shell would, and say why Node is missing."""
    from lib.node_toolchain import select_node

    environment = dict(os.environ)
    environment["PATH"] = os.pathsep.join([
        str(Path.home() / ".local/bin"), "/usr/local/go/bin", environment.get("PATH", os.defpath),
    ])
    try:
        return select_node(str(project)).environment(environment), ""
    except (OSError, ValueError) as exc:
        return environment, str(exc)


def _online(url: str) -> bool:
    parts = urlsplit(url)
    try:
        socket.create_connection((parts.hostname or "", parts.port or 443), timeout=10).close()
        return True
    except OSError:
        return False


def update_copy(url: str, source: Path, runner=subprocess.run) -> str:
    """Match the copy to the default branch, or return why that failed."""
    options: dict[str, Any] = dict(check=False, capture_output=True, text=True, timeout=GIT_SECONDS)
    try:
        if not (source / ".git").is_dir():
            partial = source.with_name(source.name + ".new")
            shutil.rmtree(partial, ignore_errors=True)
            result = run_github_git(["git", "clone", "--quiet", "--", url, str(partial)], url, runner, **options)
            if result.returncode:
                return _git_problem(result)
            partial.rename(source)
        else:
            result = run_github_git(
                ["git", "fetch", "--quiet", "--force", "--tags", "--", url, f"+HEAD:{_COPY}"],
                url, runner, cwd=str(source), **options,
            )
            if result.returncode:
                return _git_problem(result)
            for command in (["checkout", "--quiet", "--force", "--detach", _COPY], ["clean", "-ffdq"]):
                result = runner(["git", *command], cwd=str(source), **options)
                if result.returncode:
                    return _git_problem(result)
    except (OSError, TimeoutError, subprocess.SubprocessError) as exc:
        return redact_diagnostic_text(str(exc))[:MESSAGE_CHARACTERS]
    return ""


def _git_problem(result: subprocess.CompletedProcess[str]) -> str:
    lines = command_error(result, "Git failed").splitlines()
    return redact_diagnostic_text(lines[-1])[:MESSAGE_CHARACTERS]


def _state(directory: Path) -> dict[str, Any]:
    try:
        value = read_json_file(str(directory / "state.json"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) and value.get("schema") == 1 else {}


def _entry(state: dict[str, Any], name: str) -> dict[str, Any]:
    entries = state.setdefault("checks", {})
    if not isinstance(entries.get(name), dict):
        entries[name] = {}
    return entries[name]


class ScheduledChecks:
    """Run what is due and report changes. One instance owns the state directory."""

    def __init__(self, root: Path, notify: Notifier, *, sleep: Callable[[float], None] = time.sleep,
                 now: Callable[[], float] = time.time, runner=subprocess.run,
                 online: Callable[[str], bool] = _online) -> None:
        self.root, self.notify, self.sleep, self.now = root, notify, sleep, now
        self.runner, self.online = runner, online

    @contextmanager
    def _ownership(self):
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        with open(self.root / ".lock", "a", encoding="utf-8") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RuntimeError("Another live check run is in progress") from None
            yield

    def run(self, urls: list[str], workspace: Path | None = None) -> list[str]:
        """Check each repository, and those detected in workspace, and return one line for each result."""
        lines = []
        with self._ownership():
            wanted = {repository_slug(url) for url in urls}
            detected = []
            if workspace is not None:
                detected, lines = self._detect(workspace)
                detected = [url for url in detected if repository_slug(url) not in wanted]
                wanted |= {repository_slug(url) for url in (DETECTION, *detected)}
            for url in urls:
                lines += self._repository(url)
            for url in detected:
                lines += self._repository(url, detected=True)
            for directory in sorted(self.root.iterdir()):
                state = _state(directory) if directory.is_dir() and directory.name not in wanted else {}
                if state:
                    # Setup no longer selects this repository.
                    for name in list(state.get("checks", {})):
                        self._forget(state, name)
                    shutil.rmtree(directory)
                    lines.append(f"{state.get('repository', directory.name)}: no longer checked")
        return lines

    def _detect(self, workspace: Path) -> tuple[list[str], list[str]]:
        """Find projects. After a failed search, keep watching the ones already known."""
        directory = self.root / repository_slug(DETECTION)
        directory.mkdir(exist_ok=True, mode=0o700)
        state = _state(directory)
        state.update(schema=1, repository=DETECTION)
        try:
            detected, state["skipped"] = detect_repositories(workspace, self.runner)
            self._settle(state, "", "passed", "")
            lines = []
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            known = [_state(item) for item in sorted(self.root.iterdir()) if item.is_dir() and item != directory]
            detected = [item["repository"] for item in known if item]
            self._settle(state, "", "failed", str(exc)[:MESSAGE_CHARACTERS])
            lines = [f"{DETECTION} failed: {exc}"]
        self._save(directory, state)
        return detected, lines

    def _repository(self, url: str, *, detected: bool = False) -> list[str]:
        directory = self.root / repository_slug(url)
        directory.mkdir(exist_ok=True, mode=0o700)
        source, state = directory / "source", _state(directory)
        state.update(schema=1, repository=url)
        started = self.now()
        problem = update_copy(url, source, self.runner)
        if problem:
            lines = [f"{repository_name(url)}: could not update its copy: {problem}"]
            state.setdefault("updated", started)
            if not source.is_dir() and self.online(url):
                self._settle(state, "", "failed", f"The repository could not be cloned: {problem}")
            elif started - state["updated"] >= STALE_SECONDS:
                self._settle(state, "", "failed", f"Its copy could not be updated for a day: {problem}")
        else:
            lines = []
            state["updated"] = started
        try:
            manifest = load_manifest(str(source)) if source.is_dir() else None
            checks = manifest.live_checks if manifest else {}
            if not problem:
                # A detected project may stop declaring checks. A selected one should have some.
                due = detected or any(check.every for check in checks.values())
                self._settle(state, "", "passed" if due else "failed",
                             "" if due else "basaltwater.json has no live_checks with an interval")
        except (OSError, ValueError) as exc:
            # The last good results stay until a corrected manifest arrives.
            self._settle(state, "", "failed", f"basaltwater.json is not valid here: {exc}")
            checks = None
        for name in [name for name in state.get("checks", {}) if name and checks is not None
                     and (name not in checks or not checks[name].every)]:
            self._forget(state, name)
        self._save(directory, state)
        for name, check in (checks or {}).items():
            entry = _entry(state, name) if check.every else None
            if entry is None or started - entry.get("checked", 0) < check.every - EARLY_SECONDS:
                continue
            status, message = self._check(directory, name, check, unreachable=bool(problem) and not self.online(url))
            self._settle(state, name, status, message)
            self._save(directory, state)
            lines.append(f"{repository_name(url)}: {name} {status}" + (f": {message}" if message else ""))
        return lines

    def _check(self, directory: Path, name: str, check: LiveCheck, *, unreachable: bool) -> tuple[str, str]:
        source, evidence = directory / "source", directory / "evidence" / name
        environment, node_problem = check_environment(source / check.step.directory)
        status = message = ""
        for attempt in range(2):
            if attempt:
                self.sleep(CONFIRM_SECONDS)
            shutil.rmtree(evidence, ignore_errors=True)
            evidence.mkdir(parents=True, mode=0o700)
            output: deque[str] = deque(maxlen=LOG_CHUNKS)
            status, message = run_check(source, check, {**environment, EVIDENCE_VARIABLE: str(evidence)}, output.append)
            log = redact_diagnostic_text("".join(output))
            log_path = directory / f"{name}.log"
            log_path.touch(mode=0o600)
            log_path.write_text(log, encoding="utf-8")
            if status == "passed":
                shutil.rmtree(evidence, ignore_errors=True)
                return status, ""
            if unreachable:
                return "unknown", "This machine appears to be offline"
        last = next((line.strip() for line in reversed(log.splitlines()) if line.strip()), "")
        if status == "error" and node_problem:
            last = node_problem
        return "failed", f"{message}: {last}"[:MESSAGE_CHARACTERS] if last else message

    def _settle(self, state: dict[str, Any], name: str, status: str, message: str) -> None:
        """Record a result, and notify when it changed or a day passed. "" is the repository itself."""
        entry, now = _entry(state, name), self.now()
        if status == "unknown":
            # Nothing was learned, so try again on the next tick.
            entry["message"] = message
            return
        if entry.get("status") != status:
            entry["since"] = now
        entry.update(status=status, message=message, checked=now)
        if status == "failed":
            if entry.get("reported") is None or now - entry["reported"] >= REMIND_SECONDS:
                if self._send(state["repository"], name, message, failing=True):
                    entry["reported"] = now
        elif entry.get("reported") is not None and self._send(state["repository"], name, message, failing=False):
            entry["reported"] = None

    def _forget(self, state: dict[str, Any], name: str) -> None:
        entry = state["checks"].pop(name)
        if entry.get("reported") is not None:
            self._send(state["repository"], name, "This check is no longer scheduled", failing=False)

    def _send(self, url: str, name: str, message: str, *, failing: bool) -> bool:
        project = repository_name(url)
        subject = f"{project} live check {name}" if name else f"{project} live checks"
        return self.notify(
            subject=f"{subject} {'failed' if failing else 'recovered'}",
            message=message or "The check passes again", failing=failing,
            dedup_key=f"live-check:{repository_slug(url)}" + (f":{name}" if name else ""),
        )

    @staticmethod
    def _save(directory: Path, state: dict[str, Any]) -> None:
        write_json_atomic(str(directory / "state.json"), state, mode=0o600)


def skipped_repositories(root: Path | None = None) -> list[str]:
    """Return projects that declare checks but belong to someone else, as of the last search."""
    skipped = _state((default_root() if root is None else root) / repository_slug(DETECTION)).get("skipped")
    return [url for url in skipped if isinstance(url, str)] if isinstance(skipped, list) else []


def scheduled_results(root: Path | None = None) -> list[dict[str, Any]]:
    """Return the last scheduled results on this machine without running anything."""
    root = default_root() if root is None else root
    results = []
    for directory in sorted(root.iterdir()) if root.is_dir() else ():
        state = _state(directory) if directory.is_dir() else {}
        if not state:
            continue
        for name, entry in sorted(state.get("checks", {}).items()):
            if not name and entry.get("status") != "failed":
                continue
            results.append({
                "repository": state.get("repository"), "check": name or None,
                "status": entry.get("status", "pending"), "message": entry.get("message", ""),
                "checked": entry.get("checked"), "since": entry.get("since"),
                "log": str(directory / f"{name}.log") if name else None,
                "evidence": str(directory / "evidence" / name) if name else None,
            })
    return results

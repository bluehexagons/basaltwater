"""Manage the Git worktree used by an installed basaltwater launcher."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import time
from dataclasses import dataclass
from typing import Any

from lib.atomic_io import write_json_atomic
from lib.github_api import github_git_url, run_github_git
from lib.installation_info import installation_version, read_installation_metadata
from lib.operation_state import OperationStateStore
from lib.remote_utils import CommandTimeoutError, run
from lib.runtime_source import (
    OFFICIAL_SOURCE_URL, SOURCE_RESERVED_NAMES, SYSTEM_INSTALL_MARKER,
    require_runtime_source, trusted_git_command,
)
from lib.types import JSONDict
from lib.validation import validate_channel, validate_filesystem_path


CHANNEL_STATE_DIR = ".basaltwater"
CHANNEL_STATE_FILENAME = "channel.json"
_VERSION_TAG_PATTERN = re.compile(
    r"^v(?P<major>0|[1-9][0-9]*)\.(?P<minor>0|[1-9][0-9]*)\."
    r"(?P<patch>0|[1-9][0-9]*)(?P<suffix>[-+][0-9A-Za-z.-]+)?$"
)
_COMMIT_ID = re.compile(r"(?:[a-f0-9]{40}|[a-f0-9]{64})\Z")


class ChannelError(RuntimeError):
    """Raised when a managed channel cannot be inspected or changed."""


@dataclass(frozen=True)
class ChannelTarget:
    """A validated channel and the Git ref it currently resolves to."""

    channel: str
    commit: str


def managed_repository_path(script_path: str | None = None) -> str:
    """Return the Git worktree containing the active Python entry script."""

    candidate = os.path.dirname(os.path.abspath(script_path or os.path.join(os.path.dirname(__file__), "..", "basaltwater.py")))
    validate_filesystem_path(candidate, must_exist=True)
    _require_system_source(candidate)
    result = _run_git(candidate, ["rev-parse", "--show-toplevel"])
    if result.returncode != 0:
        if read_installation_metadata(candidate) is not None:
            return os.path.realpath(candidate)
        raise ChannelError(
            "This installation is neither a managed Git worktree nor an "
            "identified setup snapshot."
        )
    return os.path.realpath(result.stdout.strip())


def channel_state_path(repo_path: str) -> str:
    """Return the ignored local state path for a managed repository."""

    return os.path.join(repo_path, CHANNEL_STATE_DIR, CHANNEL_STATE_FILENAME)


def get_channel_info(repo_path: str) -> JSONDict:
    """Return the selected channel and current worktree commit."""

    _require_system_source(repo_path)
    snapshot = _setup_snapshot(repo_path)
    if snapshot is not None:
        commit = snapshot.get("commit")
        return {
            "channel": "setup-snapshot",
            "branch": snapshot.get("branch"),
            "commit": commit if isinstance(commit, str) else "unknown",
            "version": snapshot["version"],
            "dirty": snapshot.get("dirty"),
            "managed": True,
            "installation_type": "setup-snapshot",
        }

    repo_path = _validate_repository(repo_path)
    operation = _channel_operation(repo_path)
    _require_channel_settled(operation)
    commit = _current_commit(repo_path)
    state = _load_state(repo_path)
    _require_channel_settled(operation)
    if state is None:
        branch = _current_branch(repo_path)
        return {
            "channel": None,
            "branch": branch,
            "commit": commit,
            "managed": False,
        }

    _require_matching_commit(state, commit)
    state["commit"] = commit
    state["branch"] = _current_branch(repo_path)
    state["version"] = installation_version(repo_path)
    state["managed"] = True
    return state


def switch_channel(repo_path: str, channel: str, *, fresh_clone: bool = False) -> JSONDict:
    """Fetch and switch a managed worktree to ``channel``."""

    validate_channel(channel)
    _require_system_source(repo_path, mutation=True)
    if _setup_snapshot(repo_path) is not None:
        raise ChannelError(
            "Setup snapshots cannot switch channels; rerun setup from the "
            "controller source you want to deploy."
        )
    repo_path = _validate_repository(repo_path)
    with _channel_operation(repo_path).ownership() as operation:
        _recover_channel(repo_path, operation)
        if not fresh_clone:
            _require_clean_worktree(repo_path)
        _fetch_origin(repo_path)
        target = _resolve_channel(repo_path, channel)
        state = _activate_channel(repo_path, operation, target, _current_commit(repo_path))
    state.update(branch=None, managed=True)
    return state


def upgrade_channel(repo_path: str) -> JSONDict:
    """Install the newest commit currently available on the selected channel."""

    _require_system_source(repo_path, mutation=True)
    if _setup_snapshot(repo_path) is not None:
        raise ChannelError(
            "Setup snapshots are upgraded by rerunning setup from the controller."
        )
    repo_path = _validate_repository(repo_path)
    with _channel_operation(repo_path).ownership() as operation:
        _recover_channel(repo_path, operation)
        state = _load_state(repo_path)
        if state is None:
            raise ChannelError(
                "This checkout has no managed channel. Install it with install.sh "
                "or select a channel first."
            )
        _require_clean_worktree(repo_path)
        current_commit = _current_commit(repo_path)
        _require_matching_commit(state, current_commit)
        _fetch_origin(repo_path)
        target = _resolve_channel(repo_path, str(state["channel"]))
        if current_commit != target.commit:
            saved_state = _activate_channel(repo_path, operation, target, current_commit)
            branch = None
        else:
            branch = _current_branch(repo_path)
            saved_state = _save_state(repo_path, target)
    saved_state["updated"] = current_commit != target.commit
    saved_state.update(branch=branch, managed=True)
    return saved_state


def _channel_operation(repo_path: str) -> OperationStateStore:
    result = _run_git(repo_path, ["rev-parse", "--absolute-git-dir"])
    if result.returncode != 0:
        raise _git_failure("locate worktree state", result)
    git_dir = result.stdout.strip()
    validate_filesystem_path(git_dir, must_exist=True)
    return OperationStateStore(os.path.join(git_dir, "basaltwater-channel-operation.json"))


def _require_channel_settled(operation: OperationStateStore) -> None:
    try:
        os.lstat(operation.path)
    except FileNotFoundError:
        return
    raise ChannelError(f"Channel update is incomplete ({operation.path}). Run basaltw upgrade to reconcile it.")


def _require_matching_commit(state: JSONDict, commit: str) -> None:
    recorded = state.get("commit")
    if isinstance(recorded, str) and _COMMIT_ID.fullmatch(recorded) and recorded != commit:
        raise ChannelError("Checkout HEAD differs from the saved channel commit. Select a channel explicitly with basaltw channel CHANNEL.")


def _recover_channel(repo_path: str, operation: OperationStateStore) -> None:
    pending = operation.load()
    if pending is None:
        return
    previous = pending.context.get("previous_commit")
    commit = pending.context.get("target_commit")
    channel = pending.context.get("target_channel")
    if (pending.operation_type != "channel_update" or pending.resource != repo_path
            or pending.phase != "checkout" or not isinstance(channel, str)
            or not isinstance(previous, str) or not _COMMIT_ID.fullmatch(previous)
            or not isinstance(commit, str) or not _COMMIT_ID.fullmatch(commit)):
        raise ChannelError(f"Invalid channel recovery record: {operation.path}")
    validate_channel(channel)
    _require_clean_worktree(repo_path)
    observed = _current_commit(repo_path)
    state = _load_state(repo_path)
    previous_state = pending.context.get("previous_state")
    if observed == commit:
        already_published = state is not None and state.get("commit") == commit and state.get("channel") == channel
        if not already_published:
            if state != previous_state:
                raise ChannelError(f"Channel metadata changed during recovery: {operation.path}")
            _save_state(repo_path, ChannelTarget(channel, commit))
        outcome = "succeeded"
    elif observed == previous:
        if state != previous_state:
            raise ChannelError(f"Channel metadata changed during recovery: {operation.path}")
        outcome = "rolled_back"
    else:
        raise ChannelError(f"Checkout HEAD changed during channel recovery: {operation.path}")
    operation.complete(pending.operation_id, outcome=outcome, keep_ownership=True)


def _activate_channel(repo_path: str, operation: OperationStateStore,
                      target: ChannelTarget, previous: str) -> JSONDict:
    _validate_checkout(repo_path, target.commit)
    pending = operation.begin("channel_update", repo_path, "checkout", context={
        "previous_commit": previous, "previous_state": _load_state(repo_path),
        "target_commit": target.commit, "target_channel": target.channel,
    })
    _checkout(repo_path, target.commit)
    state = _save_state(repo_path, target)
    operation.complete(pending.operation_id, keep_ownership=True)
    return state


def _validate_repository(repo_path: str) -> str:
    validate_filesystem_path(repo_path, must_exist=True)
    if not os.path.isdir(repo_path):
        raise ChannelError(f"Repository path is not a directory: {repo_path}")
    result = _run_git(repo_path, ["rev-parse", "--show-toplevel"])
    if result.returncode != 0:
        raise ChannelError(f"Not a Git worktree: {repo_path}")
    return os.path.realpath(result.stdout.strip())


def _setup_snapshot(repo_path: str) -> JSONDict | None:
    """Return metadata only when ``repo_path`` is not itself a Git worktree."""

    validate_filesystem_path(repo_path, must_exist=True)
    if _run_git(repo_path, ["rev-parse", "--show-toplevel"]).returncode == 0:
        return None
    return read_installation_metadata(repo_path)


def _run_git(repo_path: str, arguments: list[str], *, url: str = "") -> subprocess.CompletedProcess[str]:
    action = arguments[0]
    trusted = _system_source(repo_path)
    if trusted:
        arguments = ["-c", f"safe.directory={os.path.abspath(repo_path)}", *arguments]
    kwargs = dict(cwd=repo_path, capture_output=True, text=True, check=False, timeout=300)
    try:
        if github_git_url(url):
            return run_github_git(["git", *arguments], url, run, trusted=trusted, remote="origin", **kwargs)
        command = (trusted_git_command(*arguments) if trusted
                   else ["env", "GIT_TERMINAL_PROMPT=0", "git", *arguments])
        return run(command, **kwargs)
    except CommandTimeoutError as exc:
        raise ChannelError(
            f'Git {action} timed out in {repo_path}; saved channel state is unchanged. '
            'Inspect git status and HEAD before retrying.'
        ) from exc


def _git_failure(action: str, result: subprocess.CompletedProcess[str]) -> ChannelError:
    details = result.stderr.strip() or result.stdout.strip() or "no additional details"
    return ChannelError(f"Git {action} failed: {details}")


def _fetch_origin(repo_path: str) -> None:
    remote = _run_git(repo_path, ["remote", "get-url", "origin"])
    if remote.returncode != 0:
        raise ChannelError("Managed repository has no origin remote")
    if _system_source(repo_path) and remote.stdout.strip() != OFFICIAL_SOURCE_URL:
        raise ChannelError(f"System channel updates require {OFFICIAL_SOURCE_URL}")
    result = _run_git(repo_path, ["fetch", "--prune", "--tags", "origin"], url=remote.stdout.strip())
    if result.returncode != 0:
        raise _git_failure("fetch", result)


def _resolve_channel(repo_path: str, channel: str) -> ChannelTarget:
    validate_channel(channel)

    if channel == "stable":
        ref = _latest_stable_tag(repo_path)
    elif channel == "dev":
        ref = "refs/remotes/origin/main"
    elif channel.startswith("v"):
        ref = f"refs/tags/{channel}"
    elif channel.startswith("branch-"):
        branch = channel.removeprefix("branch-")
        ref = f"refs/remotes/origin/{branch}"
    else:
        commit = channel.removeprefix("commit-")
        ref = commit
        if not _commit_exists(repo_path, commit):
            remote = _run_git(repo_path, ["remote", "get-url", "origin"])
            url = remote.stdout.strip() if remote.returncode == 0 else ""
            fetch_result = _run_git(repo_path, ["fetch", "origin", commit], url=url)
            if fetch_result.returncode != 0:
                raise _git_failure("fetch commit", fetch_result)

    commit = _commit_for_ref(repo_path, ref)
    return ChannelTarget(channel=channel, commit=commit)


def _latest_stable_tag(repo_path: str) -> str:
    result = _run_git(repo_path, ["tag", "--list", "v*"])
    if result.returncode != 0:
        raise _git_failure("list tags", result)

    candidates: list[tuple[tuple[int, int, int], str]] = []
    for tag in result.stdout.splitlines():
        match = _VERSION_TAG_PATTERN.fullmatch(tag.strip())
        if match is None or match.group("suffix"):
            continue
        candidates.append(
            (
                (
                    int(match.group("major")),
                    int(match.group("minor")),
                    int(match.group("patch")),
                ),
                tag.strip(),
            )
        )

    if not candidates:
        raise ChannelError("No versioned release tags are available for stable")
    return max(candidates)[1]


def _commit_for_ref(repo_path: str, ref: str) -> str:
    result = _run_git(repo_path, ["rev-parse", "--verify", f"{ref}^{{commit}}"])
    if result.returncode != 0:
        raise ChannelError(f"Channel ref does not exist: {ref}")
    return result.stdout.strip()


def _commit_exists(repo_path: str, commit: str) -> bool:
    result = _run_git(repo_path, ["cat-file", "-e", f"{commit}^{{commit}}"])
    return result.returncode == 0


def _validate_checkout(repo_path: str, ref: str) -> None:
    entry = _run_git(repo_path, ["cat-file", "-e", f"{ref}:basaltwater.py"])
    if entry.returncode != 0:
        raise ChannelError("Selected source predates Basaltwater; historical releases are unsupported")
    if _system_source(repo_path):
        tree = _run_git(repo_path, ["ls-tree", "-rz", ref])
        if tree.returncode != 0:
            raise _git_failure("inspect source tree", tree)
        for node in filter(None, tree.stdout.split("\0")):
            metadata, _, path = node.partition("\t")
            top, _, _ = path.partition("/")
            if (
                metadata.split(" ", 1)[0] not in {"100644", "100755"}
                or top in SOURCE_RESERVED_NAMES
                or (top == ".basaltwater" and path != ".basaltwater/cleanup.json")
            ):
                raise ChannelError(f"Unsafe or reserved source entry: {path!r}")


def _checkout(repo_path: str, ref: str) -> None:
    result = _run_git(repo_path, ["checkout", "--detach", ref])
    if result.returncode != 0:
        raise _git_failure("checkout", result)


def _require_clean_worktree(repo_path: str) -> None:
    result = _run_git(repo_path, ["status", "--porcelain"])
    if result.returncode != 0:
        raise _git_failure("inspect worktree", result)
    if result.stdout.strip():
        raise ChannelError(
            f"Refusing to change a worktree with local changes at {repo_path}; "
            "commit or stash them first"
        )


def _current_commit(repo_path: str) -> str:
    return _commit_for_ref(repo_path, "HEAD")


def _current_branch(repo_path: str) -> str | None:
    result = _run_git(repo_path, ["symbolic-ref", "--quiet", "--short", "HEAD"])
    branch = result.stdout.strip()
    return branch or None


def _load_state(repo_path: str) -> JSONDict | None:
    path = channel_state_path(repo_path)
    if not os.path.exists(path):
        return None
    try:
        with open(path, encoding="utf-8") as file_obj:
            state: Any = json.load(file_obj)
    except (OSError, json.JSONDecodeError) as exc:
        raise ChannelError(f"Could not read channel state: {path}") from exc
    if not isinstance(state, dict) or not isinstance(state.get("channel"), str):
        raise ChannelError(f"Invalid channel state: {path}")
    validate_channel(state["channel"])
    return dict(state)


def _save_state(repo_path: str, target: ChannelTarget) -> JSONDict:
    state: JSONDict = {
        "channel": target.channel,
        "commit": target.commit,
        "updated_at": int(time.time()),
    }
    write_json_atomic(
        channel_state_path(repo_path), state,
        mode=0o644 if _system_source(repo_path) else 0o600, sort_keys=True,
    )
    return state


def _system_source(repo_path: str) -> bool:
    return os.path.abspath(repo_path) == "/opt/basaltwater" or os.path.lexists(
        os.path.join(repo_path, SYSTEM_INSTALL_MARKER)
    )


def _require_system_source(repo_path: str, *, mutation: bool = False) -> None:
    if not _system_source(repo_path):
        return
    is_root = os.geteuid() == 0
    if mutation and not is_root:
        raise ChannelError("Changing a system channel requires root. Use the system basaltw launcher with sudo.")
    try:
        require_runtime_source(Path(repo_path), owner_uid=0, allow_unreadable_bytecode=not is_root)
    except (OSError, ValueError) as exc:
        raise ChannelError(
            "Unsafe system checkout. Reinstall from a reviewed installer or rerun setup from a trusted controller."
        ) from exc

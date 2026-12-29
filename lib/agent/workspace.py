"""Safe Git worktree lifecycle helpers for concurrent coding-agent tasks."""

from __future__ import annotations

import argparse
import hashlib
import os
from pathlib import Path
import re
import stat
import subprocess
from typing import Optional

from lib import user_paths
from lib.agent.checkout_references import checkout_references
from lib.agent.workspace_files import ignored_files, preserve_ignored as preserve_ignored_files, review_ignored
from lib.types import JSONDict
from lib.atomic_io import read_json_file, write_json_atomic
from lib.command_results import command_error
from lib.tool_results import exception_issue, exit_status, failure, success, write_result
from lib.validation import validate_filesystem_path


_TASK_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_BASE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/@{}^~:+-]{0,255}$")
_DEFAULT_WORKTREE_RELATIVE = os.path.join(
    ".local",
    "share",
    "basaltwater",
    "worktrees",
)


# Ask Git about a name inside an output directory. A pattern such as /artifacts/*
# ignores the contents and leaves the directory itself visible.
IGNORE_PROBE = "/basaltwater-ignore-probe"


class WorkspaceIssue(ValueError):
    """An actionable workspace refusal with a stable automation code."""

    def __init__(self, issue: str, message: str, remediation: str) -> None:
        super().__init__(message)
        self.issue = issue
        self.remediation = remediation


def _ownership_path(worktree: str) -> str:
    return os.path.join(os.path.dirname(worktree), f".{os.path.basename(worktree)}.basaltwater-workspace.json")


def _read_ownership(worktree: str) -> JSONDict | None:
    path = _ownership_path(worktree)
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077 or info.st_nlink != 1:
        raise WorkspaceIssue("workspace_ownership_invalid", "Unsafe workspace ownership record",
                             "Inspect the private ownership record; restore verified metadata before cleanup.")
    value = read_json_file(path, max_bytes=64 * 1024)
    if (not isinstance(value, dict) or type(value.get("version")) is not int or value["version"] != 1
            or type(value.get("uid")) is not int or value["uid"] != os.geteuid()
            or value.get("path") != worktree or not isinstance(value.get("repository"), str)
            or not isinstance(value.get("root"), str) or not isinstance(value.get("branch"), str)
            or not isinstance(value.get("task"), str) or not _TASK_NAME_RE.fullmatch(value["task"])):
        raise WorkspaceIssue("workspace_ownership_invalid", "Invalid workspace ownership record",
                             "Inspect the private ownership record; restore verified metadata before cleanup.")
    return value


def _record_ownership(worktree: str, primary: str, root: str, task: str, branch: str) -> None:
    _read_ownership(worktree)  # Preserve malformed or unsafe existing records.
    info = os.lstat(worktree)
    write_json_atomic(_ownership_path(worktree), {
        "identity": [info.st_dev, info.st_ino],
        "version": 1, "uid": os.geteuid(), "path": worktree,
        "repository": primary, "root": root, "task": task, "branch": branch,
    }, mode=0o600)


def _ownership_status(record: JSONDict, primary: str) -> JSONDict:
    ownership = _read_ownership(str(record["path"]))
    identity_matches = True
    if ownership and "identity" in ownership:
        info = os.lstat(record["path"])
        identity_matches = ownership["identity"] == [info.st_dev, info.st_ino]
    return {
        "managed": bool(ownership and identity_matches and ownership["branch"] == record["branch"]
                        and ownership["repository"] == primary
                        and user_paths.path_within(str(record["path"]), ownership["root"])),
        "task": ownership["task"] if ownership else None,
        "ownership_branch": ownership["branch"] if ownership else None,
    }


def _git(
    cwd: str,
    arguments: list[str],
    *,
    check: bool = True,
    timeout: int = 60,
) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        ["git", "-C", cwd, *arguments],
        check=False,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if check and result.returncode != 0:
        detail = command_error(result, "Git command failed")
        raise RuntimeError(detail)
    return result


def _repository_root(repository: str) -> str:
    candidate = os.path.abspath(user_paths.expand_home_path(repository, user_paths.effective_home()))
    validate_filesystem_path(candidate, must_exist=True)
    if not os.path.isdir(candidate):
        raise ValueError(f"Repository path is not a directory: {candidate}")
    result = _git(candidate, ["rev-parse", "--show-toplevel"])
    root = os.path.realpath(result.stdout.strip())
    validate_filesystem_path(root, must_exist=True)
    if not os.path.isdir(root):
        raise ValueError(f"Git repository root is not a directory: {root}")
    return root


def primary_agent_repository(path: str) -> str:
    """Resolve the primary checkout even when called from a linked worktree."""
    worktree = _repository_root(path)
    value = _git(worktree, ["rev-parse", "--git-common-dir"]).stdout.strip()
    common_dir = os.path.realpath(
        value if os.path.isabs(value) else os.path.join(worktree, value)
    )
    return _repository_root(os.path.dirname(common_dir))


def inspect_agent_worktree(path: str) -> JSONDict:
    """Report branch ancestry against the primary checkout's current commit."""
    primary = primary_agent_repository(path)
    record = _worktree_record(path, main_path=primary)
    destination = _worktree_record(primary, main_path=primary)
    ancestry = _git(
        primary,
        ["merge-base", "--is-ancestor", str(record["head"]), str(destination["head"])],
        check=False,
    )
    if ancestry.returncode not in (0, 1):
        raise RuntimeError("Could not determine task ancestry against the primary checkout")
    record.update({
        "repository": primary,
        "primary_branch": destination["branch"],
        "primary_head": destination["head"],
        "merged_into_primary": ancestry.returncode == 0,
        **_ownership_status(record, primary),
    })
    return record


def _managed_root(home: str, override: Optional[str], *, create: bool) -> str:
    resolved_home = os.path.realpath(os.path.abspath(home))
    candidate = os.path.abspath(
        user_paths.expand_home_path(override, resolved_home)
        if override
        else os.path.join(resolved_home, _DEFAULT_WORKTREE_RELATIVE)
    )
    validate_filesystem_path(candidate, must_exist=False)
    if candidate == resolved_home or not user_paths.path_within(candidate, resolved_home):
        raise ValueError("Agent worktree root must remain below the current user's home")

    relative = os.path.relpath(candidate, resolved_home)
    current = resolved_home
    for component in relative.split(os.path.sep):
        current = os.path.join(current, component)
        if os.path.lexists(current):
            if os.path.islink(current) or not os.path.isdir(current):
                raise ValueError(f"Unsafe agent worktree directory: {current}")
        elif create:
            os.mkdir(current, mode=0o700)
        else:
            raise ValueError(f"Agent worktree root does not exist: {candidate}")
    info = os.stat(candidate)
    if info.st_uid != os.geteuid() or info.st_mode & 0o022:
        raise ValueError("Agent worktree root must be owned by the current user without shared write access")
    return candidate


def _validate_task(task: str) -> str:
    if _TASK_NAME_RE.fullmatch(task) is None or ".." in task or task.endswith(".lock"):
        raise ValueError(
            "Task name must use 1-64 letters, digits, '.', '_', or '-' without '..'"
        )
    branch = f"agent/{task}"
    if _git(".", ["check-ref-format", "--branch", branch], check=False).returncode != 0:
        raise ValueError(f"Task name does not form a safe Git branch: {task}")
    return branch


def _validate_base(repository: str, base: str) -> str:
    if _BASE_RE.fullmatch(base) is None or ".." in base:
        raise ValueError(f"Unsafe Git base revision: {base}")
    result = _git(
        repository,
        ["rev-parse", "--verify", f"{base}^{{commit}}"],
    )
    commit = result.stdout.strip()
    if re.fullmatch(r"[0-9a-fA-F]{40,64}", commit) is None:
        raise RuntimeError("Git returned an invalid base commit")
    return commit


def _repository_namespace(repository: str) -> str:
    name = re.sub(r"[^A-Za-z0-9._-]+", "-", os.path.basename(repository)).strip("-.")
    if not name:
        name = "repository"
    digest = hashlib.sha256(os.fsencode(repository)).hexdigest()[:10]
    return f"{name}-{digest}"


def _worktree_record(path: str, *, main_path: Optional[str] = None) -> JSONDict:
    root = _repository_root(path)
    head = _git(root, ["rev-parse", "HEAD"]).stdout.strip()
    branch_result = _git(root, ["symbolic-ref", "-q", "--short", "HEAD"], check=False)
    status = _git(root, ["--no-optional-locks", "-c", "core.fsmonitor=false", "status",
                         "--porcelain", "--untracked-files=normal", "--ignore-submodules=none"])
    if status.stderr:
        raise RuntimeError("Git could not fully inspect worktree status")
    return {
        "path": root,
        "branch": branch_result.stdout.strip() if branch_result.returncode == 0 else None,
        "head": head,
        "dirty": bool(status.stdout),
        "main": bool(main_path and os.path.samefile(root, main_path)),
    }


def create_agent_worktree(
    repository: str,
    task: str,
    *,
    base: str = "HEAD",
    root: Optional[str] = None,
    home: Optional[str] = None,
    branch: Optional[str] = None,
) -> JSONDict:
    """Create one isolated, explicitly owned worktree and a new task branch."""
    user_home = os.path.abspath(home or user_paths.effective_home())
    repository_root = primary_agent_repository(repository)
    default_branch = _validate_task(task)
    branch = _validate_branch(repository_root, branch) if branch is not None else default_branch
    base_commit = _validate_base(repository_root, base)
    managed_root = _managed_root(user_home, root, create=True)
    namespace = os.path.join(managed_root, _repository_namespace(repository_root))
    if not os.path.exists(namespace):
        os.mkdir(namespace, mode=0o700)
    elif os.path.islink(namespace) or not os.path.isdir(namespace):
        raise ValueError(f"Unsafe agent worktree namespace: {namespace}")
    destination = os.path.join(namespace, task)
    if os.path.lexists(destination):
        raise ValueError(f"Agent worktree already exists: {destination}")
    if _git(
        repository_root,
        ["show-ref", "--verify", "--quiet", f"refs/heads/{branch}"],
        check=False,
    ).returncode == 0:
        raise ValueError(f"Agent task branch already exists: {branch}")

    try:
        _git(
            repository_root,
            ["worktree", "add", "-b", branch, destination, base_commit],
            timeout=600,
        )
    except RuntimeError:
        try:
            os.rmdir(destination)
        except OSError:
            pass
        raise
    record = _worktree_record(destination, main_path=repository_root)
    _record_ownership(destination, repository_root, managed_root, task, branch)
    record.update(
        {
            "repository": repository_root,
            "base": base,
            "base_commit": base_commit,
            "task": task,
            "managed": True,
        }
    )
    return record


def list_agent_worktrees(repository: str) -> list[JSONDict]:
    """List worktrees without exposing changed file names or file contents."""
    repository_root = primary_agent_repository(repository)
    result = _git(repository_root, ["worktree", "list", "--porcelain"])
    records: list[JSONDict] = []
    for block in result.stdout.strip().split("\n\n"):
        fields: dict[str, str | bool] = {}
        for line in block.splitlines():
            key, separator, value = line.partition(" ")
            fields[key] = value if separator else True
        path = fields.get("worktree")
        if not isinstance(path, str) or not os.path.isdir(path):
            continue
        record = _worktree_record(path, main_path=repository_root)
        record["locked"] = bool(fields.get("locked"))
        record["prunable"] = bool(fields.get("prunable"))
        record.update(_ownership_status(record, repository_root))
        records.append(record)
    return records


def _validate_branch(repository: str, branch: str) -> str:
    if not isinstance(branch, str) or not 1 <= len(branch) <= 255 or branch.startswith("-"):
        raise ValueError("Invalid workspace branch name")
    result = _git(repository, ["check-ref-format", "--branch", branch], check=False)
    if result.returncode or result.stdout.strip() != branch:
        raise ValueError("Invalid workspace branch name")
    return branch


def _cleanup_preview(path: str, home: str, root: Optional[str]) -> tuple[dict, dict]:
    """Inspect the requested registered checkout without claiming ownership."""
    managed_root = _managed_root(home, root, create=False)
    worktree = _repository_root(path)
    if worktree == managed_root or not user_paths.path_within(worktree, managed_root):
        raise ValueError("Only worktrees below the managed agent root can be removed or adopted")
    if os.stat(worktree).st_uid != os.geteuid():
        raise ValueError("Workspace must be owned by the current user")
    record = inspect_agent_worktree(worktree)
    primary = record["repository"]
    if record["main"]:
        raise ValueError("The primary repository checkout cannot be removed or adopted")
    registered = _git(primary, ["worktree", "list", "--porcelain", "-z"]).stdout
    block = next((entry for entry in registered.split("\0\0")
                  if entry.partition("\0")[0] == "worktree " + worktree), None)
    if block is None:
        raise ValueError("Workspace is not registered with its primary repository")
    ownership = _read_ownership(worktree)
    matching = bool(ownership and record["managed"] and ownership["root"] == managed_root
                    and ownership["repository"] == primary and ownership["branch"] == record["branch"])
    record.update(ownership="missing" if not ownership else "verified" if matching else "mismatch",
                  managed=matching, root=managed_root, status="preview",
                  locked=any(line.startswith("locked") for line in block.split("\0")))
    files = {}
    try:
        files = ignored_files(Path(worktree))
        record.update(review_ignored(record, files, ownership))
    except (OSError, ValueError, RuntimeError, IndexError, subprocess.SubprocessError):
        record.update(ignored_count=None, ignored_bytes=None, revision=None)
    record.update(checkout_references(Path(home), Path(worktree), Path(primary), record["branch"]))
    if record["revision"] is None:
        record["issues"].append("ignored_inventory_unavailable")
    return record, files


def _require_idle(record: dict) -> None:
    if record["issues"]:
        raise WorkspaceIssue("workspace_incomplete", "Incomplete verification: " + ", ".join(record["issues"]),
                             "Check access to the worktree, local task state and T3 database, then preview again.")
    if record["t3_references"] or record["active_tasks"] or record["locked"]:
        raise WorkspaceIssue("workspace_in_use", "Workspace is locked or referenced by T3 or an active task",
                             "Resolve the references with their owner before cleanup.")


def adopt_agent_worktree(path: str, *, task: Optional[str] = None, root: Optional[str] = None,
                        home: Optional[str] = None, dry_run: bool = False) -> JSONDict:
    """Explicitly register an existing owned worktree without moving or cleaning it."""
    user_home = os.path.abspath(home or user_paths.effective_home())
    record, _ = _cleanup_preview(path, user_home, root)
    if dry_run:
        return record
    _require_idle(record)
    primary, worktree = record["repository"], record["path"]
    branch = _validate_branch(primary, record["branch"])
    task = task or os.path.basename(worktree)
    _validate_task(task)
    _record_ownership(worktree, primary, record["root"], task, branch)
    return {**record, "task": task, "managed": True, "ownership": "verified",
            "ownership_branch": branch, "status": "adopted"}


def inspect_workspace_group(task: str, repositories: list[str]) -> JSONDict:
    """Find matching owned task branches and paths across explicitly named repositories."""
    _validate_task(task)
    workspaces, missing = [], []
    roots = list(dict.fromkeys(primary_agent_repository(path) for path in repositories))
    for primary in roots:
        matches = [record for record in list_agent_worktrees(primary) if record.get("managed") and record.get("task") == task]
        workspaces.extend({**record, "repository": primary} for record in matches)
        if not matches:
            missing.append(primary)
    return {"task": task, "workspaces": workspaces, "missing_repositories": missing}


def _require_removable(record: dict) -> None:
    if record["ownership"] == "missing":
        raise WorkspaceIssue("workspace_unowned", "Workspace has no explicit Basaltwater ownership record",
                             "Inspect the worktree, then use workspace adopt with its managed root before cleanup.")
    if not record["managed"]:
        raise WorkspaceIssue("workspace_ownership_mismatch", "Workspace no longer matches its ownership record",
                             "Inspect the repository, root and branch before explicitly adopting the worktree again.")
    if record["dirty"]:
        raise WorkspaceIssue("workspace_dirty", "Agent worktree has uncommitted or untracked changes",
                             "Review and commit or preserve the worktree changes before cleanup.")
    if not record["merged_into_primary"]:
        raise WorkspaceIssue("workspace_unmerged",
            "Agent task branch is not merged into the primary checkout's current HEAD. "
            "Cherry-pick and squash do not preserve task ancestry.",
            "Review and merge the task branch into the primary checkout, then retry cleanup.")


def remove_agent_worktree(
    path: str,
    *,
    root: Optional[str] = None,
    home: Optional[str] = None,
    dry_run: bool = False,
    preserve_ignored: Optional[str] = None,
) -> JSONDict:
    """Remove a clean, merged, idle managed worktree after preserving ignored files."""
    user_home = os.path.abspath(home or user_paths.effective_home())
    record, files = _cleanup_preview(path, user_home, root)
    _require_removable(record)
    if dry_run:
        blocked = record["issues"] or record["t3_references"] or record["active_tasks"] or record["locked"]
        record["status"] = "blocked" if blocked else "preservation_required" if files else "planned"
        return record
    _require_idle(record)
    if (files or preserve_ignored is not None) and preserve_ignored != record["revision"]:
        raise WorkspaceIssue("workspace_ignored_review", "Ignored files require a matching removal preview",
                             "Preview removal and pass its revision to --preserve-ignored to keep the exact files.")
    if files:
        record["archive"] = str(preserve_ignored_files(Path(user_home), record, files))

    primary, worktree, branch = record["repository"], record["path"], record["branch"]
    latest, _ = _cleanup_preview(worktree, user_home, root)
    _require_removable(latest)
    _require_idle(latest)
    if latest["revision"] != record["revision"]:
        raise WorkspaceIssue("workspace_changed", "Workspace changed since review", "Preview removal again.")
    _git(primary, ["worktree", "remove", "--", worktree])
    _git(primary, ["branch", "-d", "--", branch])
    os.unlink(_ownership_path(worktree))
    return {**record, "status": "removed"}


def _print_result(value: JSONDict | list[JSONDict]) -> None:
    records = value if isinstance(value, list) else [value]
    if isinstance(value, dict) and "workspaces" in value:
        records = value["workspaces"]
    for record in records:
        marker = "main" if record.get("main") else str(record.get("status") or "worktree")
        dirty = " dirty" if record.get("dirty") else ""
        print(f"{record['path']}: {record.get('branch') or 'detached'} ({marker}{dirty})")
        if "ownership" in record:
            print(f"  Ownership {record['ownership']}, locked {record['locked']}, "
                  f"T3 references {record['t3_references']}, task references {record['task_references']} "
                  f"({record['active_tasks']} active)")
            print(f"  Ignored files {record['ignored_count']}, bytes {record['ignored_bytes']}")
            for issue in record["issues"]:
                print(f"  Verification incomplete ({issue})")
            if record["status"] == "preservation_required":
                print(f"  To keep these files on removal, use --preserve-ignored {record['revision']}")
            if "archive" in record:
                print(f"  Preserved ignored files in {record['archive']}")
        if "merged_into_primary" in record:
            state = "merged" if record["merged_into_primary"] else "not merged"
            print(f"  {record['head']} {state} into {record.get('primary_branch') or 'detached primary HEAD'} "
                  f"({record['primary_head']})")


def run_agent_workspace_command(args: argparse.Namespace) -> int:
    """Run a parsed local worktree lifecycle command."""
    try:
        if args.agent_workspace_command == "create":
            value: JSONDict | list[JSONDict] = create_agent_worktree(
                args.repository,
                args.task,
                base=args.base,
                root=args.workspace_root,
                branch=getattr(args, "branch", None),
            )
        elif args.agent_workspace_command == "list":
            value = list_agent_worktrees(args.repository)
        elif args.agent_workspace_command == "status":
            value = inspect_agent_worktree(args.path)
        elif args.agent_workspace_command == "adopt":
            value = adopt_agent_worktree(args.path, task=args.task, root=args.workspace_root,
                                         dry_run=getattr(args, "dry_run", False))
        elif args.agent_workspace_command == "group":
            value = inspect_workspace_group(args.task, args.repositories)
        elif args.agent_workspace_command == "remove":
            value = remove_agent_worktree(
                args.path,
                root=args.workspace_root,
                dry_run=args.dry_run,
                preserve_ignored=getattr(args, "preserve_ignored", None),
            )
        else:
            raise WorkspaceIssue("workspace_command_required", "Agent workspace command required",
                                 "Choose create, adopt, list, group, status, or remove.")
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        issue = exc.issue if isinstance(exc, WorkspaceIssue) else exception_issue(exc)
        fields = {"remediation": getattr(exc, "remediation", "Check the path, Git state and permissions; inspect the worktree before retrying.")}
        if args.agent_workspace_command in {"create", "adopt", "remove"}:
            may_have_archived = (args.agent_workspace_command == "remove"
                                 and getattr(args, "preserve_ignored", None) and not args.dry_run)
            fields.update(stage=args.agent_workspace_command,
                          effect="none" if isinstance(exc, ValueError) and not may_have_archived else "unknown")
        result = failure(issue, str(exc), **fields)
        if getattr(args, "json", False):
            return write_result(result)
        print(f"Error: {exc}")
        return exit_status(result)
    if getattr(args, "json", False):
        return write_result(success(workspaces=value) if isinstance(value, list) else success(**value))
    _print_result(value)
    return 0

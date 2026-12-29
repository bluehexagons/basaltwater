"""Guarded removal of generated directories selected by a project cleanup policy."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import time

from lib import cleanup_paths
from lib.agent import storage_inventory as agent_storage_inventory
from lib.agent.project_cleanup import _sensitive, read_cleanup_policy
from lib.agent.dependency_cleanup import reinstall_inputs, require_inactive, require_pressure
from lib.tool_results import exception_issue, failure, success, write_result


_INVENTORY_MAX_ENTRIES = 50_000
_INVENTORY_TIMEOUT = 10
_DEPENDENCY_MAX_ENTRIES = 250_000
_DEPENDENCY_TIMEOUT = 30
_GIT_TIMEOUT = 10


class CleanupRefused(RuntimeError):
    """The repository or a selected generated directory failed preflight."""


def _reject_symlink_components(path: Path) -> None:
    """Reject a symlink at any existing component from / through path."""
    absolute = Path(os.path.abspath(path))
    current = Path(absolute.anchor)
    for component in absolute.parts[1:]:
        current /= component
        try:
            info = current.lstat()
        except FileNotFoundError:
            return
        if stat.S_ISLNK(info.st_mode):
            raise CleanupRefused(f"Refusing symlink path component: {current}")


def _identity(info: os.stat_result | None) -> tuple[int, int, int, int, int] | None:
    if info is None:
        return None
    return (info.st_dev, info.st_ino, info.st_uid, info.st_mode, info.st_mtime_ns)


def _require_private_repository(root: Path, uid: int) -> None:
    """Owner process checks require a checkout inaccessible to other accounts."""
    if root.lstat().st_uid != uid:
        raise CleanupRefused("Repository must belong to the current account")
    for ancestor in (root, *root.parents):
        info = ancestor.lstat()
        if info.st_uid == uid and not info.st_mode & 0o077:
            return
    raise CleanupRefused("Repository must be beneath an owner-only directory (for example a private home); shared checkouts require coordinated project cleanup")


def _in_use(path: Path, root: Path, uid: int, coverage: set[str]) -> bool:
    _require_private_repository(root, uid)

    def incomplete() -> None:
        message = "Open-file inspection is incomplete for non-dumpable account processes; stop builds and reviews before applying cleanup."
        coverage.add(message)

    return cleanup_paths.process_uses_path(str(path), uid=uid, include_open_files=True,
                                          on_incomplete=incomplete)


def _git_untracked_by_index(root: Path, names: list[str]) -> None:
    """Require Git to confirm that no allowlisted target contains tracked files."""
    env = os.environ.copy()
    env["GIT_OPTIONAL_LOCKS"] = "0"
    for name in names:
        command = ["git", "-C", str(root), "--no-optional-locks", "-c", "core.fsmonitor=false", "ls-files",
                   "--error-unmatch", "--", f":(literal){name}"]
        try:
            result = subprocess.run(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                    timeout=_GIT_TIMEOUT, check=False, env=env)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise CleanupRefused(f"Git preflight failed: {exc}") from exc
        if result.returncode == 0:
            raise CleanupRefused(f"Refusing generated directory containing tracked files: {name}")
        if result.returncode != 1:
            raise CleanupRefused(f"Git preflight failed with status {result.returncode}")


def _inventory_by_path(root: Path, paths: list[Path], *, dependencies: bool) -> dict[str, dict]:
    try:
        inventory = agent_storage_inventory.inspect_storage(
            home=str(root), paths=[str(path) for path in paths],
            max_entries=_DEPENDENCY_MAX_ENTRIES if dependencies else _INVENTORY_MAX_ENTRIES,
            timeout=_DEPENDENCY_TIMEOUT if dependencies else _INVENTORY_TIMEOUT,
        )
    except (OSError, ValueError) as exc:
        raise CleanupRefused(f"Storage inventory failed: {exc}") from exc
    if inventory.get("issues"):
        raise CleanupRefused(f"Storage inventory reported issues: {inventory['issues']}")
    candidates = inventory.get("candidates")
    if not isinstance(candidates, list) or len(candidates) != len(paths):
        raise CleanupRefused("Storage inventory returned an incomplete target list")
    by_path = {row.get("path"): row for row in candidates if isinstance(row, dict)}
    if set(by_path) != {str(path) for path in paths}:
        raise CleanupRefused("Storage inventory returned unexpected target paths")
    for path in paths:
        row = by_path[str(path)]
        issues = row.get("issues")
        if dependencies and row.get("hardlinked_files"):
            raise CleanupRefused("Dependency tree contains shared files")
        if issues and not (dependencies and issues == ["symlinks_skipped"]):
            raise CleanupRefused(f"Storage inventory issues for {path}: {issues}")
        if row.get("is_mountpoint"):
            raise CleanupRefused(f"Target is a mountpoint: {path}")
        if row.get("status") not in ("measured", "absent"):
            raise CleanupRefused(f"Storage inventory is incomplete for {path}: {row.get('status')}")
    return by_path


def _entry_metadata(info: os.stat_result) -> tuple:
    return (_identity(info), info.st_ctime_ns, info.st_size, info.st_blocks, info.st_nlink)


def _file_digest(parent: int, name: str, expected: os.stat_result, deadline: float) -> str:
    """Read a pinned regular file within the cleanup inspection budget."""
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    descriptor = os.open(name, flags, dir_fd=parent)
    digest = hashlib.sha256()
    expected_metadata = _entry_metadata(expected)
    try:
        current = os.fstat(descriptor)
        if (not stat.S_ISREG(current.st_mode) or current.st_uid != os.getuid()
                or _entry_metadata(current) != expected_metadata):
            raise CleanupRefused(f"File changed or has an unexpected owner during inspection: {name}")
        remaining = expected.st_size
        while remaining:
            if time.monotonic() >= deadline:
                raise CleanupRefused("File content inspection limit reached")
            chunk = os.read(descriptor, min(remaining, 1024 * 1024))
            if not chunk:
                raise CleanupRefused(f"File changed during content inspection: {name}")
            digest.update(chunk)
            remaining -= len(chunk)
        if (os.read(descriptor, 1) or _entry_metadata(os.fstat(descriptor)) != expected_metadata
                or _entry_metadata(os.stat(name, dir_fd=parent, follow_symlinks=False)) != expected_metadata):
            raise CleanupRefused(f"File changed during content inspection: {name}")
    finally:
        os.close(descriptor)
    return digest.hexdigest()


def _inspect_output(paths: list[Path], *, review: bool, dependencies: bool = False) -> dict[Path, str]:
    """Inspect selected trees, sharing deadlines and entry limits across paths."""
    remaining = _DEPENDENCY_MAX_ENTRIES if dependencies else _INVENTORY_MAX_ENTRIES
    deadline = time.monotonic() + (_DEPENDENCY_TIMEOUT if dependencies else _INVENTORY_TIMEOUT)
    try:
        mounts = agent_storage_inventory._mounts()
    except (OSError, ValueError, IndexError) as exc:
        raise CleanupRefused("Protected-content mount inspection is unavailable") from exc

    def walk(descriptor: int, absolute: Path, relative: Path, depth: int, revision) -> None:
        nonlocal remaining
        before = os.fstat(descriptor)
        with os.scandir(descriptor) as entries:
            names = []
            for entry in entries:
                if remaining <= 0 or time.monotonic() >= deadline:
                    raise CleanupRefused("Protected-content inspection limit reached")
                remaining -= 1
                names.append(entry.name)
        for name in sorted(names):
            if time.monotonic() >= deadline:
                raise CleanupRefused("Protected-content inspection limit reached")
            target, member = absolute / name, relative / name
            if _sensitive(name) or name == "node_modules" and not dependencies:
                raise CleanupRefused(f"Target contains protected content: {target}")
            info = os.stat(name, dir_fd=descriptor, follow_symlinks=False)
            directory = stat.S_ISDIR(info.st_mode)
            if dependencies and stat.S_ISLNK(info.st_mode):
                # npm's relative executable links remain inside their own tree.
                link = os.readlink(name, dir_fd=descriptor)
                if (member.parent.name != ".bin" or os.path.isabs(link) or info.st_uid != os.getuid()
                        or not target.resolve(strict=True).is_relative_to(path)
                        or not target.is_file() or str(target) in mounts):
                    raise CleanupRefused("Dependency link is not a local npm executable")
                revision.update(json.dumps([str(member), _entry_metadata(info), link]).encode("ascii") + b"\n")
                continue
            if (str(target) in mounts or info.st_dev != before.st_dev
                    or not (directory or stat.S_ISREG(info.st_mode))):
                raise CleanupRefused(f"Protected-content inspection cannot safely inspect: {target}")
            if review:
                content = None if directory else _file_digest(descriptor, name, info, deadline)
                observation = [str(member), _entry_metadata(info), content]
                revision.update(json.dumps(observation).encode("ascii") + b"\n")
            if directory:
                if depth >= 24:
                    raise CleanupRefused("Protected-content inspection depth limit reached")
                child = os.open(name, agent_storage_inventory._OPEN_DIRECTORY, dir_fd=descriptor)
                try:
                    if _identity(os.fstat(child)) != _identity(info):
                        raise CleanupRefused(f"Directory changed during protected-content inspection: {target}")
                    walk(child, target, member, depth + 1, revision)
                finally:
                    os.close(child)
        if _identity(os.fstat(descriptor)) != _identity(before):
            raise CleanupRefused(f"Directory changed during protected-content inspection: {absolute}")

    revisions = {}
    for path in paths:
        descriptor = agent_storage_inventory._open_directory(str(path))
        try:
            revision = hashlib.sha256()
            walk(descriptor, path, Path(), 0, revision)
            if review:
                revisions[path] = revision.hexdigest()
        finally:
            os.close(descriptor)
    return revisions


def _preflight(root: Path, names: list[str], *, review: bool, dependencies: bool = False) -> tuple[
    list[tuple[Path, os.stat_result | None, dict]], dict[Path, str],
]:
    _reject_symlink_components(root)
    if not root.is_dir():
        raise CleanupRefused(f"Repository root is unavailable: {root}")
    _require_private_repository(root, os.getuid())
    root_identity = root.lstat()
    paths = [root / name for name in names]
    for path in paths:
        _reject_symlink_components(path)
    before_inventory = {}
    for path in paths:
        try:
            info = path.lstat()
        except FileNotFoundError:
            info = None
        if info is not None and not stat.S_ISDIR(info.st_mode):
            raise CleanupRefused(f"Target is not a real directory: {path}")
        before_inventory[str(path)] = info
    _git_untracked_by_index(root, names)
    inventory = _inventory_by_path(root, paths, dependencies=dependencies)
    revisions = _inspect_output([path for path in paths if before_inventory[str(path)] is not None],
                                review=review, dependencies=dependencies)
    _reject_symlink_components(root)
    if _identity(root.lstat()) != _identity(root_identity):
        raise CleanupRefused("Repository root changed during preflight")
    uid = os.getuid()
    result = []
    for path in paths:
        record = inventory[str(path)]
        try:
            info = path.lstat()
        except FileNotFoundError:
            info = None
        _reject_symlink_components(path)
        if _identity(info) != _identity(before_inventory[str(path)]):
            raise CleanupRefused(f"Target changed during inventory: {path}")
        if info is None:
            if record["status"] != "absent":
                raise CleanupRefused(f"Target changed during inventory: {path}")
            result.append((path, None, record))
            continue
        if not stat.S_ISDIR(info.st_mode):
            raise CleanupRefused(f"Target is not a real directory: {path}")
        if info.st_uid != uid or record.get("owner_uid") != uid or record.get("other_owner_entries") != 0:
            raise CleanupRefused(f"Target contains entries outside the current account: {path}")
        if record["status"] != "measured":
            raise CleanupRefused(f"Target changed during inventory: {path}")
        result.append((path, info, record))
    return result, revisions


def _verify_isolated(path: str, expected_revision: str, dependencies: bool = False) -> None:
    """Refuse disposal of changed output and let the remover retain it for recovery."""
    isolated = Path(path)
    try:
        revision = _inspect_output([isolated], review=True, dependencies=dependencies)[isolated]
    except (RuntimeError, ValueError) as exc:
        raise OSError(str(exc)) from exc
    if revision != expected_revision:
        raise OSError("Generated output changed after preflight and was retained for recovery.")


def _cleanup(repository: str, rule_name: str, *, policy_path: str, apply: bool,
             review: bool, expected_revision: str | None = None) -> dict:
    stage = "preflight"
    results = []
    completed = []
    coverage: set[str] = set()
    try:
        if review and apply and expected_revision is None:
            raise CleanupRefused("Preview generated output before applying a reviewed cleanup.")
        _reject_symlink_components(Path(repository))
        policy = read_cleanup_policy(repository, policy_path=policy_path)
        rule = next((rule for rule in policy["rules"] if rule["name"] == rule_name), None) if policy else None
        if rule is None or rule["strategy"] != "generated":
            raise CleanupRefused("Select an existing generated rule; script and agent rules require their own reviewed workflow")
        root = Path(repository)
        recipes = rule.get("reinstall")
        dependencies = recipes is not None
        inputs = None
        if dependencies:
            review = True
            if apply and not expected_revision:
                raise CleanupRefused("Preview dependencies and pass --expected-revision before applying.")
        targets, contents_revisions = _preflight(root, rule["paths"], review=review, dependencies=dependencies)
        if dependencies:
            inputs = reinstall_inputs(root, recipes)
            require_inactive(root)
        revision = None
        if review:
            plan = [policy, inputs, _identity(root.lstat()), [
                (str(path), _identity(info), contents_revisions.get(path)) for path, info, _ in targets
            ]]
            revision = hashlib.sha256(json.dumps(plan, sort_keys=True).encode("ascii")).hexdigest()
            if expected_revision is not None and revision != expected_revision:
                raise CleanupRefused("The cleanup policy or files changed. Preview the rule again.")
        uid = os.getuid()
        for path, expected, record in targets:
            byte_count = record.get("allocated_bytes", 0)
            status = record["status"]
            if dependencies and expected is not None:
                require_pressure(path)
            if expected is not None and not cleanup_paths.remove_checked_path(
                    str(path), expected, uid=uid,
                    in_use=lambda selected=path: _in_use(selected, root, uid, coverage),
                    dry_run=True):
                raise CleanupRefused(f"Target is in use: {path}")
            results.append({"path": str(path), "allocated_bytes": byte_count, "status": status})
        if not apply:
            return success(status="preview", items=results, revision=revision, coverage=sorted(coverage),
                           **({"reinstall": recipes} if dependencies else {}))
        stage = "remove"
        for path, expected, _record in targets:
            if expected is None:
                continue

            def busy() -> bool:
                if dependencies:
                    if (policy != read_cleanup_policy(repository, policy_path=policy_path)
                            or reinstall_inputs(root, recipes) != inputs):
                        raise CleanupRefused("Dependency policy or inputs changed during cleanup")
                    _git_untracked_by_index(root, rule["paths"])
                    require_pressure(path)
                    require_inactive(root)
                return _in_use(path, root, uid, coverage)

            removed = cleanup_paths.remove_checked_path(
                str(path), expected, uid=uid,
                in_use=busy,
                on_isolated=(lambda isolated, selected=path: _verify_isolated(isolated, contents_revisions[selected], dependencies))
                if review else None,
            )
            if not removed:
                raise CleanupRefused(f"Target became active before removal: {path}")
            completed.append(str(path))
        return success(status="cleaned", items=results, removed=completed, coverage=sorted(coverage))
    except (RuntimeError, OSError, ValueError) as exc:
        details = {"items": results, "removed": completed, "stage": stage, "coverage": sorted(coverage)}
        details["effect"] = "partial" if completed else "none" if stage == "preflight" else "unknown"
        if isinstance(exc, cleanup_paths.CleanupPathError):
            details["recovery_path"] = exc.recovery_path
        return failure(exception_issue(exc), str(exc), **details)


def generated_cleanup(repository: str, rule_name: str, *, policy_path: str = ".basaltwater/cleanup.json",
                      apply: bool = False, expected_revision: str | None = None) -> dict:
    """Preview or apply a content-checked cleanup rule."""
    return _cleanup(repository, rule_name, policy_path=policy_path, apply=apply,
                    review=True, expected_revision=expected_revision)


def clean_generated(repository: str, rule_name: str, *, policy_path: str = ".basaltwater/cleanup.json",
                    apply: bool = False, as_json: bool = False, expected_revision: str | None = None) -> int:
    result = _cleanup(repository, rule_name, policy_path=policy_path, apply=apply,
                      review=expected_revision is not None, expected_revision=expected_revision)
    for warning in result.pop("coverage"):
        print(warning, file=sys.stderr)
    if not result.get("revision"):
        result.pop("revision", None)
    elif not as_json:
        print(f"Reviewed revision {result['revision']}")
    if as_json:
        return write_result(result)
    for item in result["items"]:
        mode = ("; apply" if apply else "; dry-run") if item["status"] != "absent" else ""
        print(f"{item['path']}: {item['allocated_bytes']} allocated bytes ({item['status']}{mode})")
    if result["ok"]:
        return 0
    print(f"clean-generated: {result['error']}", file=sys.stderr)
    if "recovery_path" in result:
        print(f"Retained for recovery: {result['recovery_path']}", file=sys.stderr)
    return 1

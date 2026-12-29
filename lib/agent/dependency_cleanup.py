"""Reinstall evidence and checkout activity for opt-in npm dependency eviction."""

from __future__ import annotations

import base64
import hashlib
import os
from pathlib import Path
import re
import shutil
import subprocess

from lib.agent.checkout_references import checkout_references
from lib.atomic_io import parse_json, read_regular_file
from lib.maintenance_defaults import user_cache_free_target
from lib.user_paths import effective_home


def _git(root: Path, *args: str) -> str:
    try:
        result = subprocess.run(
            ["git", "--no-optional-locks", "-c", "core.fsmonitor=false",
             "-C", str(root), *args], timeout=10, capture_output=True, text=True, check=True,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError("Could not verify dependency checkout and tracked inputs") from exc
    return result.stdout.strip()


def _read_input(root: Path, path: Path, digests: dict) -> dict:
    relative = str(path.relative_to(root))
    if path.resolve() != path or path.lstat().st_uid != os.getuid():
        raise ValueError(f"Unsafe dependency input: {relative}")
    literal = ":(literal)" + relative
    _git(root, "ls-files", "--error-unmatch", "--", literal)
    content = read_regular_file(str(path), max_bytes=16 * 1024 * 1024)
    if _git(root, "status", "--porcelain", "--", literal):
        raise ValueError(f"Uncommitted dependency input: {relative}")
    digests[relative] = hashlib.sha256(content).hexdigest()
    value = parse_json(content)
    if not isinstance(value, dict):
        raise ValueError(f"Invalid dependency input: {relative}")
    return value


def _pinned(package: object) -> bool:
    if not isinstance(package, dict) or package.get("link"):
        return False
    version, integrity = package.get("version"), package.get("integrity")
    if (not isinstance(version, str) or not re.fullmatch(r"\d+\.\d+\.\d+(?:[-+][\w.+-]+)?", version)
            or not isinstance(integrity, str)):
        return False
    algorithm, _, digest = integrity.partition("-")
    length = {"sha256": 32, "sha384": 48, "sha512": 64}.get(algorithm)
    try:
        return length is not None and len(base64.b64decode(digest, validate=True)) == length
    except ValueError:
        return False


def _installed(output: Path, packages: dict) -> None:
    """Require installed top-level modules to match the lock. Reject loose local files."""
    try:
        info = output.lstat()
    except FileNotFoundError:
        return
    if output.is_symlink() or not output.is_dir() or info.st_uid != os.getuid():
        raise ValueError("Unsafe dependency output directory")
    for index, entry in enumerate(output.iterdir()):
        if index >= 10000:
            raise ValueError("Dependency inventory limit")
        if entry.name in (".bin", ".package-lock.json"):
            continue
        if entry.is_symlink() or not entry.is_dir():
            raise ValueError("Unexpected local dependency entry")
        modules = entry.iterdir() if entry.name.startswith("@") else (entry,)
        for number, module in enumerate(modules):
            name = str(module.relative_to(output.parent))
            if number >= 10000 or module.is_symlink() or name not in packages:
                raise ValueError("Installed dependency is absent from the lockfile")
            manifest = read_regular_file(str(module / "package.json"), max_bytes=1024 * 1024)
            value = parse_json(manifest)
            if not isinstance(value, dict) or value.get("version") != packages[name]["version"]:
                raise ValueError("Installed dependency version differs from the lockfile")


def reinstall_inputs(root: Path, recipes: dict) -> dict:
    """Check npm ci inputs and every declared build script without running project code."""
    if _git(root, "rev-parse", "--show-toplevel") != str(root):
        raise ValueError("Dependency cleanup requires the exact checkout root")
    digests = {}
    for target, commands in recipes.items():
        parent = (root / target).parent
        manifest = _read_input(root, parent / "package.json", digests)
        lock = _read_input(root, parent / "package-lock.json", digests)
        packages = lock.get("packages")
        if (lock.get("lockfileVersion") not in (2, 3) or not isinstance(packages, dict)
                or len(packages) < 2 or not isinstance(packages.get(""), dict) or manifest.get("workspaces")
                or os.path.lexists(parent / "npm-shrinkwrap.json")):
            raise ValueError(f"Requires a standalone npm lockfile version 2 or 3 for {target}")
        for section in ("dependencies", "devDependencies", "optionalDependencies", "peerDependencies"):
            requirements = manifest.get(section, {})
            if not isinstance(requirements, dict) or requirements != packages[""].get(section, {}):
                raise ValueError(f"Lockfile differs from package.json for {target}")
            for name, requirement in requirements.items():
                if (not isinstance(requirement, str) or not requirement
                        or "node_modules/" + name not in packages):
                    raise ValueError(f"Incomplete dependency lockfile for {target}")
        for name, package in packages.items():
            if name and (not name.startswith("node_modules/") or ".." in Path(name).parts or not _pinned(package)):
                raise ValueError(f"Unpinned dependency in {target} lockfile")
        scripts = manifest.get("scripts", {})
        steps = [command[2] for command in commands[1:]]
        if (not isinstance(scripts, dict) or any(not isinstance(scripts.get(step), str)
                or not scripts[step].strip() for step in steps)
                or any(step in scripts and step not in steps for step in ("build", "build:deploy"))):
            raise ValueError(f"Missing or unknown npm build step for {target}")
        _git(root, "check-ignore", "-q", "--", "./" + target + "/")
        _installed(root / target, packages)
    return digests


def require_inactive(root: Path) -> None:
    """Check the whole checkout, including worktree or task references outside the target."""
    from lib.cleanup_paths import process_uses_path

    common = Path(_git(root, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    branch = _git(root, "branch", "--show-current") or None
    refs = checkout_references(Path(effective_home()), root, common.parent, branch)
    if refs["issues"] or refs["active_tasks"] or refs["t3_references"]:
        raise ValueError("Checkout referenced by T3 or a task, or reference inventory incomplete")
    if process_uses_path(str(root), uid=os.getuid(), include_open_files=True, ignore_cleanup_handles=True):
        raise ValueError("Checkout is active or process inspection is incomplete")


def require_pressure(path: Path) -> None:
    usage = shutil.disk_usage(path)
    if usage.free >= user_cache_free_target(usage.total):
        raise ValueError("Dependency eviction requires free-space pressure on the selected filesystem")

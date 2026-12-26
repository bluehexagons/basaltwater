"""Resolve trusted Antistatic checkouts and identify the inputs to a gate."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import platform
import stat
import subprocess

from lib.atomic_io import read_json_file
from lib.node_toolchain import inspect_project_node
from lib.t3_project import check_t3_worktree
from lib.validation import validate_filesystem_path

CATALOG = "@bluehexagons/antistatic-translations"
PROJECTS = {
    "game": ("antistatic", ["scripts/agent-play.mjs", "scripts/run-changed-tests.mjs"]),
    "animator": ("antistatic-animator", ["scripts/play.mjs"]),
    "translations": (CATALOG, ["en.ftl", "index.js"]),
}


def git(root: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(root), *args], capture_output=True, timeout=30,
        env={**os.environ, "GIT_NO_LAZY_FETCH": "1", "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0"},
    )
    if result.returncode:
        raise ValueError(f"Git {args[0]} failed in {root}: {os.fsdecode(result.stderr).strip()}")
    return os.fsdecode(result.stdout).removesuffix("\n")


def checkout(path: str) -> Path:
    validate_filesystem_path(path, must_exist=True)
    if any(name in os.environ for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR")):
        raise ValueError("Unset Git directory, worktree and index overrides before selecting checkouts")
    root = Path(path).resolve()
    if Path(git(root, "rev-parse", "--show-toplevel")) != root:
        raise ValueError(f"Select a Git checkout root: {path}")
    return root


def package(root: Path, expected: str) -> dict:
    metadata = read_json_file(str(root / "package.json"))
    if not isinstance(metadata, dict) or metadata.get("name") != expected or not metadata.get("version"):
        raise ValueError(f"Expected {expected} with a version in {root}")
    return metadata


def inspect_checkout(root: Path, role: str, required: tuple[str, ...] = ()) -> dict:
    name, files = PROJECTS[role]
    worktree = check_t3_worktree(
        str(root), required_files=["package.json", ".nvmrc", *files, *required],
    )
    for path in worktree["required_files"]:
        if not (root / path).is_file():
            raise ValueError(f"Missing working file {root / path}")
    info = package(root, name)
    node = inspect_project_node(str(root))
    if not node["healthy"]:
        raise ValueError(f"{root}: {node['issues']}")
    installed = root / "node_modules" / CATALOG
    version = package(installed, CATALOG)["version"] if installed.exists() else None
    return {
        **worktree, "path": str(root), "name": name, "version": info["version"],
        "dirty": bool(git(root, "status", "--porcelain=v1", "-z", "--untracked-files=all")),
        "node": node["selection"]["executable"], "node_version": node["tools"]["node"],
        "npm_version": node["tools"]["npm"], "installed_catalog": version,
    }


def group(repository: str, animator: str | None, translations: str | None, required=()) -> dict:
    game = checkout(repository)
    # A T3 worktree lives away from the other primary clones.
    primary = Path(git(game, "worktree", "list", "--porcelain", "-z").split("\0")[0].removeprefix("worktree "))
    roots = {
        "game": game,
        "animator": checkout(animator or str(primary.parent / "antistatic-animator")),
        "translations": checkout(translations or str(primary.parent / "antistatic-translations")),
    }
    reports = {role: inspect_checkout(root, role, required if role == "game" else ())
               for role, root in roots.items()}
    return {"checkouts": reports, "catalog_matches_version":
            reports["game"]["installed_catalog"] == reports["translations"]["version"]}


def environment(info: dict) -> dict[str, str]:
    # Keep credentials, per-thread IDs, Git overrides and shell state out of the test environment.
    keys = {"HOME", "USER", "LANG", "LC_ALL", "TZ", "PATH", "DISPLAY", "WAYLAND_DISPLAY",
            "XDG_RUNTIME_DIR", "XAUTHORITY", "LD_LIBRARY_PATH", "NODE_OPTIONS", "NVM_DIR"}
    env = {k: v for k, v in os.environ.items() if k in keys or k.startswith(
        ("ANTISTATIC_", "SDL_", "MESA_", "LIBGL_", "GALLIUM_", "DRI_", "VK_"))}
    env["PATH"] = str(Path(info["node"]).parent) + os.pathsep + env.get("PATH", os.defpath)
    env.update(JOBS="1", CMAKE_BUILD_PARALLEL_LEVEL="1", ANTISTATIC_AGENT_PLAY_JOBS="1",
               ANTISTATIC_LINT_JOBS="1", npm_config_update_notifier="false")
    return env


def file_hash(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def contents(root: Path, paths: list[str]) -> str:
    """Include working bytes, modes, symlink text, names and tracked deletions."""
    rows = []
    for name in sorted(set(paths)):
        path = root / name
        try:
            mode = path.lstat().st_mode
        except FileNotFoundError:
            rows.append((name, "missing"))
            continue
        if stat.S_ISLNK(mode):
            if not path.resolve().is_relative_to(root):
                raise ValueError(f"External input symlink prevents safe reuse: {path}")
            value = os.readlink(path)
        elif stat.S_ISREG(mode):
            value = file_hash(path)
        elif stat.S_ISDIR(mode):
            raise ValueError(f"Nested repositories are unsupported: {path}")
        else:
            raise ValueError(f"Unexpected test input: {path}")
        # The same account runs both copies. Git worktrees created under
        # different umasks can differ only in group/other permissions.
        rows.append((name, stat.S_IFMT(mode), mode & stat.S_IRWXU, value))
    return digest(rows)


def tree_hash(root: Path) -> str:
    paths = git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
    return contents(root, paths.rstrip("\0").split("\0") if paths else [])


def inputs(root: Path, info: dict, argv: list[str], env: dict) -> dict:
    modules = root / "node_modules"
    if not modules.is_dir() or modules.is_symlink():
        raise ValueError(f"Install locked dependencies in {root}")
    paths = [str(p.relative_to(root)) for p in modules.rglob("*") if p.is_symlink() or not p.is_dir()]
    paths += [".npmrc", "build/Release/antistatic.node", "build/Debug/antistatic.node"]
    node = Path(info["node"])
    return {
        "commit": git(root, "rev-parse", "HEAD"), "source": tree_hash(root),
        "index": digest(git(root, "ls-files", "--stage", "-z")), "command": argv,
        "runtime": digest([env, platform.release(), platform.machine(), file_hash(node),
                           file_hash(node.with_name("npm")), info["npm_version"], contents(root, paths)]),
    }

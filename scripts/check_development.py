#!/usr/bin/env python3
"""Offline source compilation and development-environment discovery."""

from __future__ import annotations

import argparse
import importlib.util
import os
from pathlib import Path
import py_compile
import struct
import sys
import time


ROOT = Path(__file__).resolve().parents[1]
# Managed applications and dependency trees are not maintained project sources.
EXCLUDED = {".git", ".venv", "build", "dist", "artifacts", "__pycache__",
            "node_modules", "cachyos-t3"}
DEV_MODULES = ("aiohttp", "build", "coverage", "argcomplete")


_PARALLEL_COMPILE_THRESHOLD = 64
_PARALLEL_COMPILE_MAX_WORKERS = 8
_PYC_MAGIC = importlib.util.MAGIC_NUMBER
_FRESH_MTIME_GRACE_SECONDS = 2.0


def _needs_compile(path: str, cutoff: float) -> bool:
    """Return True unless a valid, up-to-date timestamp .pyc already exists."""
    try:
        src_stat = os.stat(path)
    except OSError:
        return True
    if src_stat.st_mtime >= cutoff:
        return True
    try:
        cfile = importlib.util.cache_from_source(path)
        with open(cfile, "rb") as stream:
            header = stream.read(16)
    except OSError:
        return True
    if len(header) != 16 or header[:4] != _PYC_MAGIC:
        return True
    flags, mtime, size = struct.unpack("<III", header[4:16])
    return (
        flags != 0
        or mtime != (int(src_stat.st_mtime) & 0xFFFFFFFF)
        or size != (src_stat.st_size & 0xFFFFFFFF)
    )


def _available_cpus() -> int:
    try:
        return max(1, len(os.sched_getaffinity(0)))
    except (AttributeError, OSError):
        return max(1, os.cpu_count() or 1)


def _compile_file(path: str) -> str | None:
    try:
        py_compile.compile(path, doraise=True)
    except (OSError, py_compile.PyCompileError) as exc:
        return str(exc)
    return None


def _compile_sequential(paths: list[str]) -> str | None:
    for path in paths:
        error = _compile_file(path)
        if error is not None:
            return error
    return None


def _compile_paths(paths: list[str]) -> str | None:
    workers = min(_PARALLEL_COMPILE_MAX_WORKERS, _available_cpus())
    if len(paths) < _PARALLEL_COMPILE_THRESHOLD or workers <= 1:
        return _compile_sequential(paths)
    from concurrent.futures import ProcessPoolExecutor

    chunksize = max(1, min(64, len(paths) // (workers * 4)))
    try:
        executor = ProcessPoolExecutor(max_workers=workers)
    except OSError:
        return _compile_sequential(paths)
    try:
        for error in executor.map(_compile_file, paths, chunksize=chunksize):
            if error is not None:
                return error
    finally:
        executor.shutdown(wait=True, cancel_futures=True)
    return None


def compile_sources(root: Path, *, force: bool = False) -> int:
    """Compile maintained Python, without entering dependency trees or symlinks."""
    paths: list[str] = []
    try:
        for directory, dirs, files in os.walk(root, onerror=_raise_walk_error):
            dirs[:] = sorted(name for name in dirs
                             if name not in EXCLUDED and not name.endswith(".egg-info")
                             and not os.path.islink(os.path.join(directory, name))
                             and not os.path.exists(os.path.join(directory, name, "pyvenv.cfg")))
            for name in sorted(files):
                if name.endswith(".py"):
                    path = os.path.join(directory, name)
                    if not os.path.islink(path):
                        paths.append(path)
    except OSError as exc:
        print(f"Python compilation failed: {exc}", file=sys.stderr)
        return 1
    if force:
        stale = paths
    else:
        cutoff = time.time() - _FRESH_MTIME_GRACE_SECONDS
        stale = [path for path in paths if _needs_compile(path, cutoff)]
    error = _compile_paths(stale) if stale else None
    if error is not None:
        print(f"Python compilation failed: {error}", file=sys.stderr)
        return 1
    print(f"Compiled {len(paths)} maintained Python files")
    return 0


def _raise_walk_error(error: OSError) -> None:
    raise error


def check_dependencies() -> int:
    """Check discoverability only; pip resolves declared versions in the venv."""
    print(f"Development Python: {sys.executable}")
    missing = [name for name in DEV_MODULES if importlib.util.find_spec(name) is None]
    if missing:
        print(f"Missing development modules: {', '.join(missing)}", file=sys.stderr)
        print("Create/activate an isolated venv and install '.[dev,completion]'; "
              "see docs/agents/contributing/README.md. No packages were installed.",
              file=sys.stderr)
        return 1
    print("Development modules available (presence only; versions not verified)")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("check", choices=("compile", "dependencies"))
    parser.add_argument("--force", action="store_true", help="Recompile every file even when bytecode is current")
    args = parser.parse_args(argv)
    return compile_sources(ROOT, force=args.force) if args.check == "compile" else check_dependencies()


if __name__ == "__main__":
    raise SystemExit(main())

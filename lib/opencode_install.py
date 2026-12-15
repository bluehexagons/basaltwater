"""Stage the stable Linux CLI and protect the shared OpenCode database."""

from __future__ import annotations

from contextlib import closing
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
import time

from lib.opencode_version import MINIMUM_V2, opencode_version
from lib.agent_cli import _agent_update_lock
from lib.remote_utils import run
from lib.validation import validate_filesystem_path


_BINARY = ".opencode/bin/opencode"
_DATABASE = ".local/share/opencode/opencode.db"
_RECOVERY_FILES = (
    _BINARY, _DATABASE, ".local/share/opencode/auth.json",
    ".config/opencode/plugins/basaltwater-context.js",
    ".config/opencode/plugins/.basaltwater-context-state.json",
)


def _check_path(path: Path) -> None:
    validate_filesystem_path(str(path))
    if path.resolve() != path or path.is_symlink():
        raise ValueError(f"Refusing linked OpenCode path: {path}")
    if path.exists() and (not path.is_file() or path.stat().st_uid != os.geteuid()):
        raise ValueError(f"Expected a user-owned OpenCode file: {path}")


def _require_idle(binary: Path) -> None:
    if not binary.exists():
        return
    for exe in Path("/proc").glob("[0-9]*/exe"):
        try:
            active = exe.samefile(binary)
        except (FileNotFoundError, PermissionError, ProcessLookupError):
            continue
        if active:
            raise RuntimeError("Close OpenCode and let the T3 provider go idle before rerunning setup")


def _save_recovery(home: Path, state: Path) -> None:
    sources = [home / name for name in _RECOVERY_FILES]
    for path in sources:
        _check_path(path)
    if not any(path.exists() for path in sources):
        return
    _require_idle(home / _BINARY)
    recovery = Path(tempfile.mkdtemp(prefix="opencode-before-v2-", dir=state))
    for source in sources:
        if not source.exists():
            continue
        target = recovery / source.relative_to(home)
        target.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        target.touch(mode=0o600)
        if source == home / _DATABASE:
            # Include committed WAL pages without copying transient sidecars.
            deadline = time.monotonic() + 120

            def check_timeout(_status: int, _remaining: int, _total: int) -> None:
                if time.monotonic() > deadline:
                    raise TimeoutError("Timed out saving the OpenCode database")

            with (closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as reader,
                  closing(sqlite3.connect(target)) as writer):
                reader.backup(writer, pages=1024, progress=check_timeout)
        else:
            shutil.copyfile(source, target)
            if source == home / _BINARY:
                target.chmod(0o700)
    print(f"  Saved private OpenCode recovery files in {recovery}", flush=True)


def install_opencode(script: str, environment: dict[str, str], state: Path) -> int:
    """Run as the provider user. Publish only the verified CLI, never the legacy shim."""
    home = Path(environment["HOME"])
    binary = home / _BINARY
    _check_path(binary)
    if binary.exists() and not os.access(binary, os.X_OK):
        raise ValueError(f"OpenCode cannot run from {binary}. Inspect the existing entry.")
    binary.parent.mkdir(parents=True, exist_ok=True)
    with (_agent_update_lock(str(home)),
          tempfile.TemporaryDirectory(dir=binary.parent, prefix=".install-") as directory):
        # Keep installer PATH edits, version pins and registry overrides out of setup.
        env = {"HOME": directory, "PATH": "/usr/bin:/bin", "NO_COLOR": "1", "CI": "1"}
        result = run(["/bin/bash", script, "--no-modify-path"], env=env, cwd=directory,
                     input_data="", check=False, timeout=3600)
        if result.returncode:
            return result.returncode
        candidate = Path(directory) / _BINARY
        _check_path(candidate)
        probe = run([str(candidate), "--version"], env=env, cwd=directory,
                    check=False, capture_output=True, timeout=20)
        version = opencode_version(probe.stdout or "")
        if probe.returncode or not version or not MINIMUM_V2 <= version < (3, 0, 0):
            raise RuntimeError("The OpenCode installer did not provide a qualified stable 2.x CLI")
        _save_recovery(home, state)
        _require_idle(binary)
        os.replace(candidate, binary)
        print(f"  Installed OpenCode {'.'.join(map(str, version))} at {binary}")
    return 0

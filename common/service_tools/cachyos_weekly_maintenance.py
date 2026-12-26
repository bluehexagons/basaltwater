#!/usr/bin/env python3
"""Run weekly CachyOS cleanup and deliver its result as the desktop account."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import pwd
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from lib.streamed_process import run_captured

LAUNCHER = ROOT / "common/service_tools/user_cache_launcher.py"
PACKAGE_CLEANUP = ROOT / "common/cachyos_cleanup.py"


def _safe_account(username: str):
    from lib.validators import validate_username

    if not validate_username(username):
        raise ValueError("invalid maintenance account")
    account = pwd.getpwnam(username)
    if account.pw_uid == 0:
        raise ValueError("weekly maintenance requires a non-root desktop account")
    return account


def _user_command(account, script: Path, *args: str) -> list[str]:
    return ["/usr/bin/setpriv", f"--reuid={account.pw_uid}", f"--regid={account.pw_gid}",
            "--clear-groups", "--inh-caps=-all", "--ambient-caps=-all", "--bounding-set=-all",
            "--no-new-privs", "--", "/usr/bin/python3", "-I", str(script), *args]


def _desktop_script(account) -> Path:
    """Form the user-managed checkout path without resolving it as root."""
    return Path(account.pw_dir) / ".local/share/basaltwater/common/service_tools/cachyos_maintenance_notifications.py"


def _snapshot(account, *, capacity_only: bool = False) -> dict[str, int] | None:
    env = {"HOME": account.pw_dir, "USER": account.pw_name, "LOGNAME": account.pw_name,
           "PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8"}
    try:
        flag = "--capacity-only" if capacity_only else "--snapshot"
        result = run_captured(_user_command(account, _desktop_script(account), flag),
                              env=env, cwd="/", max_bytes=8192, timeout=120)
        value = json.loads(result.stdout) if result.returncode == 0 else None
        keys = {"home_free_bytes"}
        if not capacity_only:
            keys.update({"development_archive_count", "development_archive_bytes", "development_evidence_files"})
        if isinstance(value, dict) and all(type(value.get(k)) is int and 0 <= value[k] < 2**64 for k in keys):
            return {k: value[k] for k in keys}
        return None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _notify(account, summary: dict[str, object]) -> None:
    env = {"HOME": account.pw_dir, "USER": account.pw_name, "LOGNAME": account.pw_name,
           "PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8"}
    result = subprocess.run(_user_command(account, _desktop_script(account)), input=json.dumps(summary), text=True,
                            env=env, cwd="/", timeout=360, check=False)
    if result.returncode:
        print("Weekly notification delivery incomplete. Check notify status as the desktop user.", file=sys.stderr)


def run_weekly(username: str) -> int:
    if os.geteuid() != 0 or not sys.flags.isolated:
        raise PermissionError("run the managed CachyOS weekly maintenance entrypoint as root with isolated Python")
    account = _safe_account(username)
    result: dict[str, object] = {"reclaimed_bytes": 0, "archive_count": 0, "free_bytes": None,
                                 "disk_pressure": False, "warnings": [], "failures": []}
    before = _snapshot(account, capacity_only=True)
    env = {"HOME": account.pw_dir, "USER": account.pw_name, "LOGNAME": account.pw_name,
           "PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C.UTF-8"}

    try:
        user_cache = subprocess.run(
            ["/usr/bin/python3", "-I", str(LAUNCHER), "--user", username],
            env=env, cwd="/", timeout=3600, check=False,
        )
        user_cache_failed = user_cache.returncode != 0
    except (OSError, subprocess.SubprocessError):
        user_cache_failed = True
    if user_cache_failed:
        result["failures"].append("User cache cleanup failed; inspect its systemd journal output.")

    # Measure before package pruning, which can share the home filesystem.
    after = _snapshot(account)
    try:
        command = ["/usr/bin/python3", "-I", str(PACKAGE_CLEANUP), "--apply", "--json"]
        if (ROOT / ".compact-packages").is_file():
            command.append("--compact")
        package_cache = run_captured(
            command,
            env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"}, max_bytes=8192, timeout=1800,
        )
        package_result = json.loads(package_cache.stdout)
        if isinstance(package_result, dict):
            result.update({key: package_result[key] for key in (
                "reclaimed_bytes", "archive_count", "free_bytes", "disk_pressure", "warnings"
            ) if key in package_result})
            if package_cache.returncode or package_result.get("failures"):
                result["failures"].append("Pacman cache cleanup failed; inspect the systemd journal.")
        else:
            raise ValueError("invalid result")
    except (OSError, ValueError, TypeError, subprocess.SubprocessError):
        result["failures"].append("Pacman cache cleanup returned an unreadable summary.")

    if before is None or after is None:
        result["warnings"].append("User cache space change and development archive inventory were unavailable.")
    else:
        result["user_reclaimed_bytes"] = max(0, after["home_free_bytes"] - before["home_free_bytes"])
        result["user_space_measurement"] = "estimated home-filesystem free-space change"
        result["development_archive_count"] = after["development_archive_count"]
        result["development_archive_bytes"] = after["development_archive_bytes"]
        result["development_evidence_files"] = after["development_evidence_files"]
        remaining = _snapshot(account, capacity_only=True)
        result["remaining_home_free_bytes"] = (remaining or after)["home_free_bytes"]
        if result["remaining_home_free_bytes"] < 2 * 1024**3:
            result["disk_pressure"] = True
    print("Weekly cleanup result", json.dumps(result, sort_keys=True), flush=True)
    try:
        _notify(account, result)
    except (OSError, subprocess.SubprocessError):
        print("Weekly notification worker unavailable", file=sys.stderr)
    return 1 if result["failures"] else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--user", required=True)
    args = parser.parse_args(argv)
    try:
        return run_weekly(args.user)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        print(f"CachyOS weekly maintenance failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

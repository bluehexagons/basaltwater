#!/usr/bin/env python3
"""Run bounded system cleanup and post-cleanup capacity checks."""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from logging import ERROR, INFO, WARNING, DEBUG

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '../..'))

from lib.agent.storage_inventory import _mounts
from lib.disk_utils import filesystem_usage_percent
from lib.kernel_cleanup import obsolete_kernel_packages, obsolete_manual_kernels
from lib.logging_utils import get_service_logger, log_event
from lib.atomic_io import write_json_atomic
from lib.cleanup_paths import process_uses_path, remove_checked_path
from lib.maintenance_defaults import (
    APT_LOCK_OPTIONS,
    CLEANUP_COMMAND_TIMEOUT_SECONDS,
    CRASH_REPORT_DIRS,
    CRASH_REPORT_PATTERNS,
    BASALTWATER_TMP_DIRS,
    JOURNAL_MAX_AGE,
    JOURNAL_MAX_USE,
    STALE_CRASH_REPORT_MAX_AGE_DAYS,
    STALE_BASALTWATER_TMP_MAX_AGE_DAYS,
    STORAGE_CRITICAL_PERCENT,
    STORAGE_WARNING_PERCENT,
)
from lib.machine_state import is_container
from lib.maintenance_lock import maintenance_lock
from lib.maintenance_results import maintenance_report, note_deferred, note_reclaimed, reporting
from lib.security_activity import managed_maintenance_activity
from lib.proxmox.preflight import (
    check_proxmox_installation,
    check_proxmox_update_safety,
    is_proxmox_host,
)
from lib.notifications import load_notification_configs_from_state, send_notification_safe
from lib.types import BYTES_PER_MB
from lib.streamed_process import CommandOutputLimitError, run_captured
from lib.temporary_storage import clean_temporary_artifacts
from lib.validation import validate_filesystem_path, validate_positive_integer
from lib.vm_storage import PLACED_ROOT


logger = get_service_logger('cleanup_maintenance', 'common', use_syslog=True)
STATE_FILE = "/var/lib/basaltwater/cleanup_maintenance_state.json"
_CRASH_REPORT_RE = re.compile(rf"^(?:{'|'.join(CRASH_REPORT_PATTERNS)})$")
_REMOTE_FILESYSTEM_TYPES = {
    "9p",
    "ceph",
    "cifs",
    "glusterfs",
    "nfs",
    "nfs4",
    "smb3",
    "sshfs",
}


def _load_state() -> dict[str, object]:
    """Load notification state used to suppress repeated storage alerts."""
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as handle:
            state = json.load(handle)
    except (OSError, json.JSONDecodeError):
        return {}
    return state if isinstance(state, dict) else {}


def _save_state(state: dict[str, object]) -> None:
    """Persist cleanup notification state atomically."""
    validate_filesystem_path(STATE_FILE, must_exist=False)
    write_json_atomic(STATE_FILE, state, mode=0o600, sort_keys=True)


def _storage_pressure_fingerprint(crowded: dict[str, dict[str, int]]) -> str:
    """Return a stable threshold-based identity for current pressure."""
    pressure: dict[str, str] = {}
    for mount_point, usage in sorted(crowded.items()):
        critical = (
            usage.get("usage_percent", 0) >= STORAGE_CRITICAL_PERCENT
            or usage.get("inode_usage_percent", 0) >= STORAGE_CRITICAL_PERCENT
        )
        pressure[mount_point] = "critical" if critical else "warning"
    return json.dumps(pressure, sort_keys=True, separators=(",", ":"))


def run_command(
    command: list[str],
    env: dict[str, str] | None = None,
    timeout: int = CLEANUP_COMMAND_TIMEOUT_SECONDS,
) -> subprocess.CompletedProcess[str]:
    """Capture bounded output under the shared process-group supervisor."""
    return run_captured(command, env=env, timeout=timeout)


def run_cleanup_command(
    command: list[str],
    action: str,
    env: dict[str, str] | None = None,
) -> str | None:
    """Run a cleanup command and return a failure summary when it fails."""
    try:
        result = run_command(command, env=env)
    except subprocess.TimeoutExpired:
        details = f"timed out after {CLEANUP_COMMAND_TIMEOUT_SECONDS}s"
        log_event(logger, f"{action} timed out", level=WARNING, stderr=details)
        return f"{action}: {details}"
    except CommandOutputLimitError as exc:
        log_event(logger, f"{action} output exceeded its limit", level=WARNING)
        return f"{action}: {exc}"
    except OSError as exc:
        details = str(exc)
        log_event(logger, f"{action} could not run", level=WARNING, stderr=details)
        return f"{action}: {details}"

    if result.returncode != 0:
        details = result.stderr.strip() or result.stdout.strip() or f"{action} failed"
        log_event(logger, f"{action} failed", level=WARNING, stderr=details)
        return f"{action}: {details}"

    log_event(logger, f"{action} completed", level=INFO)
    return None


@contextmanager
def _measured(size: Callable[[], int | None]) -> Iterator[None]:
    """Note how much a cleanup command freed, going by ``size`` before and after it."""
    before = size() if reporting() else None
    yield
    after = size() if before is not None else None
    if before is not None and after is not None:
        note_reclaimed(before - after)


def _files_size(*directories: str) -> int:
    """Return the space used by files below the directories that exist."""
    total = 0
    for directory in directories:
        for root, _folders, files in os.walk(directory):
            for name in files:
                try:
                    total += os.lstat(os.path.join(root, name)).st_blocks * 512
                except OSError:
                    continue
    return total


def _installed_packages_size() -> int | None:
    """Return dpkg's own estimate of the space that installed packages use."""
    try:
        result = run_command(["dpkg-query", "--show", "--showformat=${db:Status-Status} ${Installed-Size}\\n"], timeout=60)
    except (OSError, subprocess.SubprocessError, CommandOutputLimitError):
        return None
    if result.returncode != 0:
        return None
    rows = (line.split() for line in result.stdout.splitlines())
    return sum(int(row[1]) * 1024 for row in rows if len(row) == 2 and row[0] == "installed" and row[1].isdigit())


def cleanup_apt_cache() -> list[str]:
    """Clean APT package caches when apt-get is available."""
    apt_get = shutil.which("apt-get")
    if not apt_get:
        log_event(logger, "apt-get not found, skipping APT cache cleanup")
        return []

    env = os.environ.copy()
    env["DEBIAN_FRONTEND"] = "noninteractive"

    # `apt-get clean` clears the entire local archive cache, subsuming `autoclean`.
    failure = run_cleanup_command(
        [apt_get, "clean"] + APT_LOCK_OPTIONS,
        "APT clean",
        env=env,
    )
    return [failure] if failure else []


def cleanup_unused_packages() -> list[str]:
    """Purge packages APT marks unused.

    APT's configured kernel-retention policy protects kernels it considers
    required. Residual configuration is deliberately retained: purging a
    removed package can run maintainer hooks for unit names now owned by an
    installed replacement (for example, ifupdown and ifupdown2 both use
    networking.service).
    """
    if is_proxmox_host():
        return cleanup_proxmox_kernels()
    apt_get = shutil.which("apt-get")
    if not apt_get:
        log_event(logger, "apt-get not found, skipping unused package cleanup")
        return []

    env = os.environ.copy()
    env["DEBIAN_FRONTEND"] = "noninteractive"
    try:
        kernels = obsolete_manual_kernels()
    except (OSError, subprocess.SubprocessError, ValueError, RuntimeError) as exc:
        log_event(logger, "Kernel retention inspection failed", level=WARNING, error=str(exc))
        return [f"kernel retention inspection: {exc}"]
    if kernels:
        log_event(logger, "Returning obsolete kernels to automatic package management", packages=",".join(kernels))
        failure = run_cleanup_command(
            ["apt-mark", "auto"] + kernels,
            "Obsolete kernel selection cleanup",
            env=env,
        )
        if failure:
            return [failure]
    failure = run_cleanup_command(
        [apt_get, "autoremove", "--purge", "-y", "-qq"] + APT_LOCK_OPTIONS,
        "APT unused package cleanup",
        env=env,
    )
    return [failure] if failure else []


def _validate_kernel_simulation(stdout: str, kernels: list[str]) -> None:
    """Reject dependency changes outside the selected obsolete kernels."""
    summary = re.search(r"^(\d+) upgraded, (\d+) newly installed, (\d+) to remove\b", stdout, re.MULTILINE)
    removed = []
    for line in stdout.splitlines():
        fields = line.split()
        if not fields:
            continue
        if fields[0] in ("Inst", "Conf"):
            raise ValueError("Kernel purge would install or configure packages")
        if fields[0] in ("Remv", "Purg"):
            if len(fields) < 2 or fields[1] not in kernels:
                raise ValueError("Kernel purge would remove packages outside the kernel plan")
            removed.append(fields[1])
    if (
        not summary or summary.group(1, 2) != ("0", "0")
        or int(summary.group(3)) != len(kernels)
        or set(removed) != set(kernels) or len(removed) != len(kernels)
    ):
        raise ValueError("Could not verify the complete kernel purge simulation")


def cleanup_proxmox_kernels() -> list[str]:
    """Remove only verified obsolete kernels; leave broad autoremove to operators.

    Called within cleanup's package lock. An APT hook checks the real removal
    plan and boot-retention policy under APT's locks before dpkg can act.
    """
    try:
        check_proxmox_installation()
        report = check_proxmox_update_safety(allow_inactive_storage=True)
        for warning in report.warnings:
            log_event(logger, "Proxmox maintenance warning", level=WARNING, warning=warning)
        kernels = obsolete_kernel_packages()
        if not kernels:
            log_event(logger, "No obsolete Proxmox kernels eligible for cleanup")
            return []
        apt_get = shutil.which("apt-get")
        if not apt_get:
            raise RuntimeError("apt-get is unavailable")
        guard = os.path.join(os.path.dirname(os.path.abspath(__file__)), "kernel_cleanup_guard.py")
        validate_filesystem_path(guard, must_exist=True)
        hook = shlex.join([guard] + kernels)
        # APT keys hook options by the command's first whitespace-delimited token.
        hook_key = hook.split(" ", 1)[0]
        options = APT_LOCK_OPTIONS + [
            "--no-upgrade", "--no-install-recommends", "-q=0",
            "-o", "APT::Get::AutomaticRemove=false",
        ]
        command = [apt_get, "purge"] + options
        env = os.environ.copy()
        env.update(DEBIAN_FRONTEND="noninteractive", LC_ALL="C")
        simulated = run_command(command + ["--simulate", "--"] + kernels, env=env)
        if simulated.returncode != 0 or simulated.stderr.strip():
            raise RuntimeError(simulated.stderr.strip() or "APT kernel purge simulation failed")
        _validate_kernel_simulation(simulated.stdout, kernels)
        check_proxmox_update_safety(allow_inactive_storage=True)
        log_event(logger, "Removing obsolete Proxmox kernels", packages=",".join(kernels))
        failure = run_cleanup_command(
            command + [
                "-y", "-o", f"DPkg::Pre-Install-Pkgs::={hook}",
                "-o", f"DPkg::Tools::Options::{hook_key}::Version=2",
                "-o", f"DPkg::Tools::Options::{hook_key}::InfoFD=0",
                "--",
            ] + kernels,
            "Proxmox obsolete kernel cleanup", env=env,
        )
        if failure:
            return [failure]
        check_proxmox_update_safety(allow_inactive_storage=True)
        return []
    except (OSError, subprocess.SubprocessError, RuntimeError, ValueError) as exc:
        log_event(logger, "Proxmox kernel cleanup stopped", level=WARNING, error=str(exc))
        return [f"Proxmox kernel cleanup: {exc}"]


def audit_package_database() -> str | None:
    """Report incomplete or inconsistent dpkg package state without repairing it."""
    dpkg = shutil.which("dpkg")
    if not dpkg:
        log_event(logger, "dpkg not found, skipping package database audit")
        return None

    try:
        result = run_command([dpkg, "--audit"], timeout=60)
    except subprocess.TimeoutExpired:
        details = "timed out after 60s"
        log_event(logger, "Package database audit timed out", level=WARNING, error=details)
        return f"package database audit: {details}"
    except CommandOutputLimitError as exc:
        log_event(logger, "Package database audit output exceeded its limit", level=WARNING)
        return f"package database audit: {exc}"
    except OSError as exc:
        details = str(exc)
        log_event(logger, "Package database audit could not run", level=WARNING, error=details)
        return f"package database audit: {details}"

    details = result.stdout.strip() or result.stderr.strip()
    if result.returncode != 0 or details:
        details = details or f"dpkg exited {result.returncode}"
        log_event(logger, "Package database audit found issues", level=WARNING, error=details)
        return f"package database audit: {details}"

    log_event(logger, "Package database audit completed", level=INFO)
    return None


def cleanup_package_tasks() -> list[str]:
    """Serialize package cleanup with setup, updates, and restart checks.

    Setup already owns this lock. Its child cleanup can still run the bounded
    non-package tasks while leaving APT work for a later scheduled run.
    """
    try:
        with maintenance_lock() as acquired:
            if not acquired:
                note_deferred("packages", "maintenance_running")
                log_event(logger, "Package cleanup deferred while setup or maintenance is running")
                return []
            audit_failure = audit_package_database()
            if audit_failure:
                return [audit_failure]
            with managed_maintenance_activity("apt_cleanup"):
                with _measured(lambda: _files_size("/var/cache/apt/archives")):
                    failures = cleanup_apt_cache()
                with _measured(_installed_packages_size):
                    failures.extend(cleanup_unused_packages())
                return failures
    except (OSError, ValueError) as exc:
        log_event(logger, "Package cleanup stopped", level=ERROR, error=str(exc))
        return [f"package cleanup lock: {exc}"]


def run_optional_cleanup(
    executable_names: list[str],
    args: list[str],
    action: str,
) -> str | None:
    """Run an optional cleanup command when its executable is installed."""
    for executable_name in executable_names:
        executable_path = shutil.which(executable_name)
        if executable_path:
            return run_cleanup_command([executable_path] + args, action)

    log_event(logger, f"{action} not available, skipping")
    return None


def cleanup_filesystem_free_space() -> str | None:
    """Return unused blocks to storage on hosts that own their filesystems."""
    if is_container():
        log_event(logger, "Skipping filesystem trim inside container")
        return None

    systemctl = shutil.which("systemctl")
    if systemctl:
        try:
            timer_status = run_command(
                [systemctl, "is-active", "--quiet", "fstrim.timer"],
                timeout=10,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            log_event(
                logger,
                "Could not inspect native filesystem trim timer",
                level=WARNING,
                error=str(exc),
            )
        else:
            if timer_status.returncode == 0:
                log_event(logger, "Native filesystem trim timer is active, skipping fallback trim")
                return None

    return run_optional_cleanup(
        ["fstrim"],
        ["--all", "--verbose", "--quiet-unsupported"],
        "filesystem trim",
    )


def cleanup_stale_crash_reports(
    crash_dir: str = "/var/crash",
    max_age_days: int = STALE_CRASH_REPORT_MAX_AGE_DAYS,
) -> list[str]:
    """Remove recognized regular crash-report files after the retention window."""
    validate_filesystem_path(crash_dir, must_exist=False)
    max_age_days = validate_positive_integer(str(max_age_days), "max age days")
    try:
        entries = list(os.scandir(crash_dir))
    except FileNotFoundError:
        return []
    except OSError as exc:
        details = str(exc)
        log_event(
            logger,
            "Failed to list crash reports",
            level=WARNING,
            crash_dir=crash_dir,
            error=details,
        )
        return [f"crash report cleanup: {details}"]

    cutoff = time.time() - (max_age_days * 24 * 60 * 60)
    failures: list[str] = []
    removed_count = 0
    for entry in entries:
        if not _CRASH_REPORT_RE.fullmatch(entry.name):
            continue
        try:
            if not entry.is_file(follow_symlinks=False):
                continue
            expected = entry.stat(follow_symlinks=False)
            if expected.st_mtime > cutoff:
                continue
            if not remove_checked_path(entry.path, expected, uid=expected.st_uid,
                                       in_use=lambda: process_uses_path(entry.path, uid=expected.st_uid),
                                       on_isolated=lambda recovery: log_event(logger, "Isolated stale crash report for disposal", path=entry.path, recovery_path=recovery)):
                continue
            removed_count += 1
        except OSError as exc:
            details = str(exc)
            log_event(
                logger,
                "Failed to remove stale crash report",
                level=WARNING,
                path=entry.path,
                error=details,
                recovery_path=getattr(exc, "recovery_path", None),
            )
            failures.append(f"{entry.path}: {details}")

    if removed_count:
        log_event(
            logger,
            "Removed stale crash reports",
            crash_dir=crash_dir,
            max_age_days=max_age_days,
            removed_count=removed_count,
        )
    return failures


def cleanup_stale_basaltwater_tmp_artifacts(
    tmp_dir: str = "/tmp",
    max_age_days: int = STALE_BASALTWATER_TMP_MAX_AGE_DAYS,
) -> list[str]:
    """Remove stale basaltwater temp files/directories left by interrupted runs."""
    report = clean_temporary_artifacts(tmp_dir, apply=True, max_age_days=max_age_days)
    if report["selected"] or report["deferred"]:
        log_event(
            logger,
            "Checked stale Basaltwater temporary artifacts",
            tmp_dir=tmp_dir,
            max_age_days=max_age_days,
            removed_count=report["selected"],
            deferred_count=report["deferred"],
        )
    if report["deferred"]:
        note_deferred("temporary-artifacts", "active")
    for failure in report["failures"]:
        log_event(logger, "Basaltwater temporary cleanup failed", level=WARNING, error=failure)
    return report["failures"]


def log_tmp_usage(tmp_dir: str = "/tmp") -> None:
    """Log current disk usage for a temporary directory."""
    try:
        usage = shutil.disk_usage(tmp_dir)
        total_mb = usage.total // BYTES_PER_MB
        used_mb = usage.used // BYTES_PER_MB
        free_mb = max(0, usage.free) // BYTES_PER_MB
        usage_percent = filesystem_usage_percent(usage.used, usage.free)
        log_event(
            logger,
            "Temp directory usage",
            level=DEBUG,
            tmp_dir=tmp_dir,
            total_mb=total_mb,
            used_mb=used_mb,
            free_mb=free_mb,
            usage_percent=usage_percent,
        )
    except OSError as exc:
        log_event(
            logger,
            "Could not read temp directory usage",
            level=WARNING,
            tmp_dir=tmp_dir,
            error=str(exc),
        )


def discover_local_mount_points() -> tuple[list[str], bool]:
    """Return local mount points and whether filesystem discovery completed."""
    targets = {"/"}
    complete = True
    try:
        mounts = _mounts()
        targets.update(path for path in BASALTWATER_TMP_DIRS if mounts.get(path) in {"tmpfs", "ramfs"})
    except (OSError, ValueError) as exc:
        log_event(logger, "Could not discover temporary filesystems", level=WARNING, error=str(exc))
        complete = False
    fallback = sorted(targets)
    findmnt = shutil.which("findmnt")
    if not findmnt:
        log_event(logger, "findmnt not found, using fallback filesystem inventory")
        return fallback, False

    try:
        result = run_command(
            [findmnt, "--json", "--real", "--output", "TARGET,FSTYPE,FSROOT"],
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        log_event(
            logger,
            "Could not discover local filesystems, using fallback inventory",
            level=WARNING,
            error=str(exc),
        )
        return fallback, False

    if result.returncode != 0:
        details = result.stderr.strip() or f"findmnt exited {result.returncode}"
        log_event(
            logger,
            "Could not discover local filesystems, using fallback inventory",
            level=WARNING,
            error=details,
        )
        return fallback, False

    try:
        document = json.loads(result.stdout)
    except (json.JSONDecodeError, TypeError):
        log_event(
            logger,
            "Could not parse local filesystem inventory, using fallback inventory",
            level=WARNING,
        )
        return fallback, False
    filesystems = document.get("filesystems") if isinstance(document, dict) else None
    if not isinstance(filesystems, list):
        log_event(
            logger,
            "Invalid local filesystem inventory, using fallback inventory",
            level=WARNING,
        )
        return fallback, False

    def collect_targets(nodes: object) -> None:
        nonlocal complete
        if not isinstance(nodes, list):
            complete = False
            return
        for node in nodes:
            if not isinstance(node, dict):
                complete = False
                continue
            target = node.get("target")
            filesystem_type = node.get("fstype")
            if str(node.get("fsroot", "")).startswith(PLACED_ROOT):
                pass  # An alert names the data disk, not a directory on it.
            elif not isinstance(target, str) or not os.path.isabs(target) or not isinstance(filesystem_type, str):
                complete = False
            elif filesystem_type not in _REMOTE_FILESYSTEM_TYPES and not filesystem_type.startswith("fuse."):
                try:
                    validate_filesystem_path(target, must_exist=True)
                except ValueError:
                    complete = False
                    log_event(
                        logger,
                        "Skipping invalid filesystem mount point",
                        level=WARNING,
                        target=target,
                    )
                else:
                    targets.add(target)
            if "children" in node:
                collect_targets(node["children"])

    collect_targets(filesystems)
    return sorted(targets, key=lambda target: (target != "/", target.count("/"), target)), complete


def collect_local_storage_usage() -> tuple[dict[str, dict[str, int]], bool]:
    """Collect block and inode usage and retain discovery and probe failures."""
    usage_by_mount: dict[str, dict[str, int]] = {}
    seen_filesystems: set[tuple[int, int, int, int]] = set()
    mount_points, complete = discover_local_mount_points()
    for mount_point in mount_points:
        try:
            stat_result = os.stat(mount_point)
            filesystem_stats = os.statvfs(mount_point)
        except OSError as exc:
            complete = False
            log_event(
                logger,
                "Could not inspect local filesystem usage",
                level=WARNING,
                mount_point=mount_point,
                error=str(exc),
            )
            continue

        blocks = filesystem_stats.f_blocks
        used_blocks = blocks - filesystem_stats.f_bfree
        available = max(0, filesystem_stats.f_bavail)
        percent = filesystem_usage_percent(used_blocks, available)
        if blocks <= 0 or percent is None:
            complete = False
            log_event(logger, "Local filesystem capacity unavailable", level=WARNING, mount_point=mount_point)
            continue
        block_size = filesystem_stats.f_frsize or filesystem_stats.f_bsize
        inode_total = filesystem_stats.f_files
        inode_used = max(0, inode_total - filesystem_stats.f_ffree)
        usage = {
            "total_mb": blocks * block_size // BYTES_PER_MB,
            "used_mb": used_blocks * block_size // BYTES_PER_MB,
            "free_mb": available * block_size // BYTES_PER_MB,
            "usage_percent": percent,
            "inode_usage_percent": filesystem_usage_percent(inode_used, filesystem_stats.f_ffree) or 0,
        }
        signature = (stat_result.st_dev, usage["total_mb"], usage["used_mb"], usage["free_mb"])
        if signature in seen_filesystems:
            continue
        seen_filesystems.add(signature)
        usage_by_mount[mount_point] = usage
    return usage_by_mount, complete


def notify_if_storage_still_low(notification_configs) -> None:
    """Notify on storage-pressure transitions, not every maintenance run."""
    usage_by_mount, complete = collect_local_storage_usage()
    crowded = {
        mount_point: usage
        for mount_point, usage in usage_by_mount.items()
        if usage.get("usage_percent", 0) >= STORAGE_WARNING_PERCENT
        or usage.get("inode_usage_percent", 0) >= STORAGE_WARNING_PERCENT
    }
    state = _load_state() if notification_configs else {}
    previous_fingerprint = state.get("storage_pressure_fingerprint")
    if not isinstance(previous_fingerprint, str):
        previous_fingerprint = ""

    if not crowded:
        if previous_fingerprint and not complete:
            log_event(logger, "Storage pressure recovery deferred because the scan was incomplete", level=WARNING)
        elif previous_fingerprint:
            delivered = send_notification_safe(
                notification_configs,
                subject="Info: storage pressure recovered",
                job="cleanup_maintenance",
                status="info",
                message="All monitored local filesystems are below storage thresholds after cleanup.",
                details="Previous storage pressure has cleared.",
                logger=logger,
                event_type="maintenance.storage",
                state="resolved",
                dedup_key="cleanup:storage-pressure",
            )
            if delivered:
                state.pop("storage_pressure_fingerprint", None)
                state.pop("storage_pressure_since", None)
                _save_state(state)
        return

    fingerprint = _storage_pressure_fingerprint(crowded)
    if fingerprint == previous_fingerprint:
        log_event(
            logger,
            "Storage pressure remains unchanged; notification suppressed",
            fingerprint=fingerprint,
        )
        return

    critical = any(
        usage.get("usage_percent", 0) >= STORAGE_CRITICAL_PERCENT
        or usage.get("inode_usage_percent", 0) >= STORAGE_CRITICAL_PERCENT
        for usage in crowded.values()
    )
    status = "error" if critical else "warning"
    subject = (
        "Error: storage still low after cleanup"
        if status == "error"
        else "Warning: storage still low after cleanup"
    )
    message = (
        f"{len(crowded)} local filesystem(s) remain above storage thresholds after cleanup"
    )
    detail_lines = []
    for mount_point, usage in crowded.items():
        detail_lines.append(
            f"{mount_point}: space={usage.get('usage_percent', 0)}%, "
            f"inodes={usage.get('inode_usage_percent', 0)}%, "
            f"free={usage.get('free_mb', 0)} MB, total={usage.get('total_mb', 0)} MB"
        )
    details = "\n".join(detail_lines)

    log_event(
        logger,
        "Storage remains low after cleanup",
        level=ERROR if status == "error" else WARNING,
        affected_mounts=len(crowded),
        critical=critical,
    )
    delivered = send_notification_safe(
        notification_configs,
        subject=subject,
        job="cleanup_maintenance",
        status=status,
        message=message,
        details=details,
        logger=logger,
        event_type="maintenance.storage",
        state="firing",
        dedup_key="cleanup:storage-pressure",
        actions=["Free space or inodes on the affected filesystems and review large consumers."],
    )
    if delivered and notification_configs:
        state["storage_pressure_fingerprint"] = fingerprint
        state["storage_pressure_since"] = state.get("storage_pressure_since") or time.time()
        _save_state(state)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments so --help and unexpected flags never execute cleanup."""
    parser = argparse.ArgumentParser(
        description="Run bounded system cleanup and post-cleanup capacity checks.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Run system cleanup tasks and notify on failures."""
    if argv is not None:
        parse_args(argv)
    with maintenance_report("cleanup-maintenance", reclaims=True):
        return _run_cleanup()


def _run_cleanup() -> int:
    log_event(logger, "Starting cleanup maintenance")
    notification_configs = load_notification_configs_from_state(logger)

    failures = cleanup_package_tasks()

    tmpfiles_failure = run_optional_cleanup(["systemd-tmpfiles"], ["--clean"], "systemd tmpfiles cleanup")
    with _measured(lambda: _files_size("/var/log/journal", "/run/log/journal")):
        journal_failure = run_optional_cleanup(
            ["journalctl"],
            [
                "--rotate",
                f"--vacuum-size={JOURNAL_MAX_USE}",
                f"--vacuum-time={JOURNAL_MAX_AGE}",
            ],
            "journal rotation and vacuum",
        )
    for failure in (
        tmpfiles_failure,
        journal_failure,
        run_optional_cleanup(["logrotate"], ["/etc/logrotate.conf"], "log rotation"),
    ):
        if failure:
            failures.append(failure)

    for tmp_dir in BASALTWATER_TMP_DIRS:
        log_tmp_usage(tmp_dir)
        failures.extend(cleanup_stale_basaltwater_tmp_artifacts(tmp_dir=tmp_dir))
    for crash_dir in CRASH_REPORT_DIRS:
        failures.extend(cleanup_stale_crash_reports(crash_dir=crash_dir))
    trim_failure = cleanup_filesystem_free_space()
    if trim_failure:
        failures.append(trim_failure)
    notify_if_storage_still_low(notification_configs)

    if failures:
        send_notification_safe(
            notification_configs,
            subject="Error: cleanup maintenance failed",
            job="cleanup_maintenance",
            status="error",
            message="One or more cleanup maintenance tasks failed",
            details="\n".join(failures),
            logger=logger,
            event_type="maintenance.cleanup",
            state="firing",
            dedup_key="cleanup:failure",
            actions=["Review the failed maintenance tasks and their underlying system errors."],
            data={
                "schema_version": 1,
                "failure_count": len(failures),
                "failures": failures,
            },
        )
        return 1

    log_event(logger, "Cleanup maintenance completed successfully")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

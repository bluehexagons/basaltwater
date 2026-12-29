#!/usr/bin/env python3
"""Unified storage operations orchestrator for sync and scrub.

This script is the single entry point for all storage operations.
It reads sync/scrub specs from machine state and executes them in order:
1. Sync operations (rsync source -> destination)
2. Scrub full verify+repair (if interval elapsed)
3. Parity updates (fast mode for new/changed files)

Uses file locking to prevent concurrent runs.
"""

from __future__ import annotations

import sys
import os
import io
import fcntl
import json
import math
import stat
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Optional
from logging import ERROR, WARNING
from pathlib import Path

# Add lib directory to path
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '../..'))

from lib.logging_utils import get_service_logger, log_event
from lib.atomic_io import write_json_atomic
from lib.notifications import (
    notification_configs_from_state,
    notification_level_from_state,
    parse_notification_args,
    send_notification_safe,
)
from lib.machine_state import load_setup_config
from lib.mount_utils import get_mount_ancestor
from lib.task_utils import (
    BackupOptions, needs_mount_check, parse_backup_options, unavailable_sync_subtrees,
    validate_configured_storage_mounts, validate_sync_paths,
)
from lib.runtime_config import RuntimeConfig
from lib.state_read import StateReadError, read_state_object
from lib.storage_controls import load_paused, require_no_setup_recovery, scheduled_specs
from lib.storage_routines import SPEC_FIELDS, configured_routines, routine_identity, validate_routine
from lib.validation import validate_filesystem_path
from sync.service_tools.sync_rsync import SyncPrecautions
from sync.service_tools.scrub_runner import run_scrub_supervised

# Constants
LOCK_FILE = "/run/lock/storage-ops.lock"
STATE_FILE = "/var/lib/storage-ops/last_run.json"
LOG_DIR = "/var/log/storage-ops"

# Frequency in seconds
FREQUENCY_SECONDS = {
    "hourly": 3600,
    "daily": 86400,
    "weekly": 604800,
    "biweekly": 1209600,  # 14 days
    "monthly": 2592000,
    "bimonthly": 5184000,  # ~60 days
}


class OperationLock:
    """Context manager for storage operations lock."""
    
    def __init__(self, lock_path: str):
        self.lock_path = lock_path
        self.lock_file: Optional[io.TextIOWrapper] = None
        self.acquired = False
    
    def acquire(self, blocking: bool = False, timeout: float = 300.0) -> bool:
        """Acquire lock with optional blocking and timeout."""
        validate_filesystem_path(self.lock_path, must_exist=False)
        # Ensure parent directory exists
        os.makedirs(os.path.dirname(self.lock_path), exist_ok=True)
        
        # /run/lock can be shared and sticky. Do not follow a precreated link or
        # trust another user's inode; retain a regular, private lock across runs.
        descriptor = os.open(self.lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        try:
            info = os.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022:
                raise ValueError("Unsafe storage operation lock")
            self.lock_file = os.fdopen(descriptor, 'a+')
        except BaseException:
            os.close(descriptor)
            raise
        try:
            if blocking:
                start_time = time.time()
                while True:
                    try:
                        fcntl.flock(self.lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                        self.acquired = True
                        return True
                    except (IOError, OSError):
                        if time.time() - start_time >= timeout:
                            if self.lock_file:
                                self.lock_file.close()
                                self.lock_file = None
                            return False
                        time.sleep(1.0)
            else:
                try:
                    fcntl.flock(self.lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    self.acquired = True
                    return True
                except (IOError, OSError):
                    if self.lock_file:
                        self.lock_file.close()
                        self.lock_file = None
                    return False
        except Exception:
            if self.lock_file:
                self.lock_file.close()
                self.lock_file = None
            raise
    
    def release(self) -> None:
        """Release the lock while retaining its stable filesystem inode."""
        if self.acquired and self.lock_file:
            try:
                fcntl.flock(self.lock_file.fileno(), fcntl.LOCK_UN)
            except (IOError, OSError):
                pass
            finally:
                try:
                    self.lock_file.close()
                except OSError:
                    pass
                self.acquired = False
                self.lock_file = None
    
    def __enter__(self):
        return self
    
    def __exit__(self, exc_type, exc_val, exc_tb):
        self.release()
        return False


def load_last_run() -> dict:
    """Read cadence and retry state without resetting corrupt recovery evidence."""
    state = read_state_object(STATE_FILE, versioned=False)
    if state is None:
        return {}

    def valid_timestamp(value: object) -> bool:
        try:
            return type(value) in {int, float} and math.isfinite(value) and value >= 0
        except OverflowError:
            return False

    for op_id, timestamp in state.items():
        if op_id != '_attempts' and (not op_id or not valid_timestamp(timestamp)):
            raise StateReadError(STATE_FILE, f"invalid completion timestamp for {op_id!r}")
    attempts = state.get('_attempts', {})
    if not isinstance(attempts, dict):
        raise StateReadError(STATE_FILE, "invalid retry history")
    for op_id, entry in attempts.items():
        if not op_id or not isinstance(entry, dict):
            raise StateReadError(STATE_FILE, "invalid retry entry")
        failed_at, retry_after = entry.get('failed_at'), entry.get('retry_after')
        if (type(entry.get('failures')) is not int or not 1 <= entry['failures'] <= 6
                or not valid_timestamp(failed_at) or not valid_timestamp(retry_after)
                or not failed_at <= retry_after <= failed_at + 86400):
            raise StateReadError(STATE_FILE, f"invalid retry entry for {op_id!r}")
    return state


def save_last_run(state: dict) -> None:
    """Save last run timestamps atomically."""
    validate_filesystem_path(STATE_FILE, must_exist=False)
    write_json_atomic(STATE_FILE, state, mode=0o600, sort_keys=True)


def retry_delay_remaining(state: dict, op_id: str) -> float:
    """Bound retries independently of the last successfully completed cadence."""
    attempts = state.get('_attempts', {})
    entry = attempts.get(op_id) if isinstance(attempts, dict) else None
    if not isinstance(entry, dict):
        return 0.0
    try:
        failed_at, retry_after = float(entry['failed_at']), float(entry['retry_after'])
    except (KeyError, TypeError, ValueError, OverflowError):
        return 0.0
    now = time.time()
    if not (math.isfinite(failed_at) and math.isfinite(retry_after)
            and failed_at <= now < retry_after <= failed_at + 86400):
        return 0.0
    return retry_after - now


def record_attempt(state: dict, op_id: str, completed: bool) -> None:
    attempts = state.get('_attempts', {})
    attempts = dict(attempts) if isinstance(attempts, dict) else {}
    if completed:
        attempts.pop(op_id, None)
    else:
        previous = attempts.get(op_id, {})
        count = previous.get('failures', 0) if isinstance(previous, dict) else 0
        count = min(count, 5) if type(count) is int and count >= 0 else 0
        now = time.time()
        attempts[op_id] = {'failures': count + 1, 'failed_at': now,
                           'retry_after': now + min(3600 * (2 ** count), 86400)}
    if attempts:
        state['_attempts'] = attempts
    else:
        state.pop('_attempts', None)


def is_operation_due(last_run: dict, op_id: str, interval: str, first_run_default: bool = True) -> bool:
    """Check if an operation is due based on its interval.
    
    Args:
        last_run: Dict of operation IDs to last run timestamps
        op_id: Unique operation identifier
        interval: Interval string (e.g. "hourly", "daily", "monthly")
        first_run_default: Whether to return True on first run (when last_time is None).
                          Set to False for expensive operations that shouldn't run immediately.
    
    Returns:
        True if operation should run now
    """
    attempts = last_run.get('_attempts')
    if isinstance(attempts, dict) and op_id in attempts:
        # An explicit run may have failed before the regular interval was due.
        return not retry_delay_remaining(last_run, op_id)
    last_time = last_run.get(op_id)
    if last_time is None:
        return first_run_default
    
    interval_sec = FREQUENCY_SECONDS.get(interval, FREQUENCY_SECONDS["hourly"])
    try:
        timestamp = float(last_time)
    except (TypeError, ValueError, OverflowError):
        return True
    if not math.isfinite(timestamp):
        return True
    elapsed = time.time() - timestamp
    return elapsed < 0 or elapsed >= interval_sec


def resolve_scrub_database_path(directory: str, database: str) -> str:
    """Resolve scrub database path, handling relative paths.
    
    Scrub specs may store the database as a relative path (e.g. '.pardatabase').
    This must be resolved relative to the scrub directory before use.
    """
    if not database.startswith('/'):
        database = os.path.join(directory, database)
    return os.path.normpath(database)


def _operation_id(kind: str, first: str, second: str) -> str:
    """Keep unambiguous historical keys and encode pairs that contain colons."""
    if ':' in first or ':' in second:
        return f"{kind}-v2:" + json.dumps([first, second], separators=(",", ":"))
    return f"{kind}:{first}:{second}"


def get_sync_op_id(source: str, destination: str) -> str:
    """Generate unique ID for sync operation."""
    return _operation_id("sync", source, destination)


def get_scrub_op_id(directory: str, database: str) -> str:
    """Generate unique ID for scrub operation."""
    return _operation_id("scrub", directory, database)


def get_parity_op_id(directory: str, database: str) -> str:
    """Generate unique ID for parity update operation."""
    return _operation_id("parity", directory, database)


def validate_mounts_for_operation(
    paths: list[str], config: RuntimeConfig, operation_type: str, *,
    mounted_roots: frozenset[str] | None = None,
) -> tuple[bool, str]:
    """Validate that all required mounts are available.
    
    For paths that don't exist yet (e.g., sync destinations), validates that
    the mount ancestor exists. This allows rsync to create the destination
    directory on a mounted filesystem.
    """
    for path in paths:
        try:
            validate_configured_storage_mounts(path, config, mounted_roots=mounted_roots)
        except (OSError, ValueError, RuntimeError) as exc:
            return False, str(exc)
        needs_check = needs_mount_check(path, config)
        path = os.path.realpath(path)
        if needs_check or needs_mount_check(path, config):
            if mounted_roots is not None:
                ancestors = [
                    root for root in mounted_roots
                    if root != '/' and os.path.commonpath([path, root]) == root
                ]
                if not ancestors:
                    return False, f"No mounted filesystem found for {path} ({operation_type})"
                continue
            # Check if path exists
            path_exists = os.path.exists(path)
            
            if path_exists:
                # Path exists - validate it's on a mounted filesystem
                mount_ancestor = get_mount_ancestor(path)
                if not mount_ancestor:
                    return False, f"No mounted filesystem found for {path} ({operation_type})"
                if not os.path.ismount(mount_ancestor):
                    return False, f"Mount {mount_ancestor} not available for {operation_type}"
            else:
                # Path doesn't exist - check if parent mount exists
                # Walk up the directory tree to find an existing ancestor
                current = path
                while current and current != '/':
                    parent = os.path.dirname(current)
                    if parent == current:  # Reached root
                        break
                    if os.path.exists(parent):
                        # Found an existing parent - verify it's mounted
                        mount_ancestor = get_mount_ancestor(parent)
                        if not mount_ancestor:
                            return False, f"No mounted filesystem found for {path} (parent {parent} not mounted)"
                        if not os.path.ismount(mount_ancestor):
                            return False, f"Mount {mount_ancestor} not available for {operation_type}"
                        # Mount is valid - path can be created on this filesystem
                        break
                    current = parent
                else:
                    # No existing parent found - error
                    return False, f"Path {path} not available (possibly unmounted)"

    return True, ""


@dataclass(frozen=True)
class SyncIntegrity:
    """Limit integrity precautions to affected paths without stopping backups."""

    excluded_paths: tuple[str, ...] = ()
    warning: str = ""
    copy_new_only: bool = False
    mount_excluded_paths: tuple[str, ...] = ()


def run_sync(source: str, destination: str, logger, *, config: RuntimeConfig,
             precautions: SyncPrecautions | None = None,
             options: BackupOptions = BackupOptions(),
             completed_before: bool = False) -> tuple[bool, str]:
    """Execute rsync sync operation."""
    from sync.service_tools.sync_rsync import run_rsync_with_notifications

    if precautions is None:
        precautions = SyncPrecautions()
    
    # Logging is handled by run_rsync_with_notifications
    
    try:
        result = run_rsync_with_notifications(
            source, destination, suppress_notifications=True,
            config=config,
            check_integrity=True,
            precautions=precautions,
            options=options,
            completed_before=completed_before,
        )
        if result == 0 and precautions.retry_required:
            return True, "Sync transferred available paths; mount coverage is incomplete and requires retry"
        return result == 0, f"Sync {'completed' if result == 0 else 'failed'} with exit code {result}"
    except Exception as e:
        log_event(logger, "Sync failed", level=ERROR, source=source, destination=destination, error=str(e))
        return False, str(e)


def validate_sync_integrity(
    source: str, destination: str, config: RuntimeConfig, *,
    mounted_roots: frozenset[str] | None = None, restore_points: bool = False,
) -> SyncIntegrity:
    """Reject parity destinations and collect precautions for recorded findings."""
    from sync.service_tools.scrub_findings import Findings, QUARANTINE_DIR
    from lib.setup_rules.storage import validate_scrub_specs

    def overlaps(first: Path, second: Path) -> bool:
        return first.is_relative_to(second) or second.is_relative_to(first)

    validate_sync_paths(source, destination)
    validate_scrub_specs(config.scrub_specs)
    source_path, destination_path = Path(source).resolve(), Path(destination).resolve()
    if QUARANTINE_DIR in source_path.parts or QUARANTINE_DIR in destination_path.parts:
        raise ValueError("Sync endpoints cannot traverse quarantine")
    excluded_paths: set[str] = set()
    unresolved_paths: set[str] = set()
    warnings: list[str] = []
    copy_new_only = False
    for directory, database, _redundancy, _interval in config.scrub_specs:
        database = resolve_scrub_database_path(directory, database)
        root, parity = Path(directory).resolve(), Path(database).resolve()
        if overlaps(destination_path, parity):
            raise ValueError(f"Sync destination overlaps scrub database {database}; move parity outside the mirror destination")
        if not any(overlaps(endpoint, root) for endpoint in (source_path, destination_path)):
            continue
        try:
            valid, error = validate_mounts_for_operation(
                [database], config, "sync integrity check", mounted_roots=mounted_roots,
            )
            if not valid:
                raise RuntimeError(error)
            report = Findings(directory, database)
            dispositions = report.data.get("dispositions", {})
            protected = {*report.data["files"], *dispositions}
            if dispositions or os.path.lexists(root / QUARANTINE_DIR):
                protected.add(QUARANTINE_DIR)
            covering_finding = None
            for relative in protected:
                active = relative != QUARANTINE_DIR and report.active(relative)
                disposed = relative != QUARANTINE_DIR and report.disposed(relative)
                if relative != QUARANTINE_DIR and not active and not disposed:
                    continue
                incomplete_disposition = (
                    disposed and dispositions.get(relative, {}).get("state") != "completed"
                )
                affected = root / relative
                for endpoint in (source_path, destination_path):
                    if affected.is_relative_to(endpoint) and affected != endpoint:
                        path = affected.relative_to(endpoint).as_posix()
                        validate_filesystem_path(path)
                        excluded_paths.add(path)
                        if active or incomplete_disposition:
                            unresolved_paths.add(path)
                    elif endpoint.is_relative_to(affected):
                        covering_finding = affected
            if covering_finding is not None:
                copy_new_only = True
                warnings.append(f"Finding covers the sync root: {covering_finding}")
        except (OSError, ValueError, RuntimeError) as exc:
            copy_new_only = True
            for endpoint in (source_path, destination_path):
                quarantine = root / QUARANTINE_DIR
                if quarantine.is_relative_to(endpoint) and quarantine != endpoint:
                    excluded_paths.add(quarantine.relative_to(endpoint).as_posix())
            warnings.append(f"Cannot read complete integrity findings for {directory}: {exc}")
    if unresolved_paths:
        sample = ", ".join(sorted(unresolved_paths)[:5])
        warnings.insert(0, f"Preserved {len(unresolved_paths)} path(s) with unresolved integrity findings: {sample}; inspect with basaltw scrub")
    unavailable = unavailable_sync_subtrees(
        source, destination, config, mounted_roots=mounted_roots,
    )
    if unavailable:
        excluded_paths.update(unavailable)
        warnings.append(f"Preserved {len(unavailable)} subtree(s) on unavailable configured mounts: {', '.join(unavailable[:5])}")
    if copy_new_only:
        warnings.append("Keeping every existing restore point until findings are available" if restore_points else
                        "Copying new files only; existing destination files and deletions are preserved until findings are available")
    return SyncIntegrity(tuple(sorted(excluded_paths)), "; ".join(warnings), copy_new_only,
                         mount_excluded_paths=unavailable)


def run_scrub(
    directory: str, database: str, redundancy: str, verify: bool, logger, *,
    config: RuntimeConfig | None = None,
    warnings: list[str] | None = None,
) -> tuple[bool, str, bool]:
    """Return success, message, and completion independently of integrity findings."""
    mode = "full verify+repair" if verify else "parity update only"
    log_event(logger, "Starting scrub", directory=directory, mode=mode)

    try:
        from lib.validation import validate_redundancy_percentage

        validate_redundancy_percentage(redundancy)
        scrub_result = run_scrub_supervised(
            directory,
            database,
            redundancy,
            verify,
            config or RuntimeConfig.from_dict({}),
            log_dir=LOG_DIR,
            suppress_notifications=True,
        )
        if not isinstance(scrub_result, dict) or type(scrub_result.get("ok")) is not bool \
                or type(scrub_result.get("completed")) is not bool:
            return False, f"Scrub returned an invalid worker report for {directory}", False
        completed = scrub_result["completed"]
        unrepairable_count = scrub_result.get("files_unrepairable_count", 0)
        unrepairable = scrub_result.get("files_unrepairable", [])
        failed_count = scrub_result.get("files_failed_count", 0)
        repaired_count = scrub_result.get("files_repaired", 0)
        report_error = scrub_result.get("error")
        if type(unrepairable_count) is not int or unrepairable_count < 0 \
                or type(failed_count) is not int or failed_count < 0 \
                or type(repaired_count) is not int or repaired_count < 0 \
                or not isinstance(unrepairable, list) \
                or len(unrepairable) > 5 \
                or any(not isinstance(path, str) or not path for path in unrepairable) \
                or unrepairable_count < len(unrepairable) \
                or bool(unrepairable_count) != bool(unrepairable) \
                or len(unrepairable) != min(unrepairable_count, 5) \
                or (report_error is not None and not isinstance(report_error, str)) \
                or (scrub_result["ok"] and report_error is not None) \
                or (completed and failed_count) \
                or (completed and not scrub_result["ok"] and not unrepairable_count) \
                or (completed and report_error is not None) \
                or (not completed and scrub_result["ok"]):
            return False, f"Scrub returned invalid finding details for {directory}", False
        if repaired_count:
            warning = f"Repaired {repaired_count} file(s); original data and parity retained for inspection"
            log_event(logger, "Scrub repaired files", level=WARNING, files_repaired=repaired_count)
            if warnings is not None:
                warnings.append(warning)
        if unrepairable_count:
            sample = ", ".join(unrepairable[:5])
            extra = f" (and {unrepairable_count - len(unrepairable)} more)" if unrepairable_count > len(unrepairable) else ""
            return False, f"Scrub found {unrepairable_count} unresolved integrity finding(s) in {directory}: {sample}{extra}. Inspect with basaltw scrub inspect HOST --file PATH", completed
        if not scrub_result["ok"]:
            return False, scrub_result.get("error") or f"Scrub did not complete cleanly for {directory}", completed
        return True, f"Scrub completed for {directory}", completed
    except ValueError as e:
        error_msg = f"Invalid redundancy value '{redundancy}': {e}"
        log_event(logger, "Invalid scrub redundancy", level=ERROR, directory=directory, redundancy=redundancy, error=str(e))
        return False, error_msg, False
    except Exception as e:
        log_event(logger, "Scrub failed", level=ERROR, directory=directory, error=str(e))
        return False, str(e), False


def execute_storage_operations(*, selection: dict | None = None) -> dict:
    """Run scheduled work, or one explicitly reviewed routine irrespective of cadence.

    The caller owns the storage lock. Selection never removes scrub declarations
    from the RuntimeConfig passed to mirror integrity guards.
    """
    # Use console output only (not syslog) since systemd captures stdout/stderr to journal
    # Using both would create duplicate log entries
    logger = get_service_logger('storage-ops', 'operations', use_syslog=False, console_output=True)
    
    results = {
        "syncs": [],
        "scrubs": [],
        "parity_updates": [],
        "start_time": datetime.now().isoformat(),
        "end_time": None,
        "success": True,
    }
    
    # Load configuration
    config_dict = load_setup_config()
    if not config_dict:
        log_event(logger, "No configuration found in machine state", level=ERROR)
        results["success"] = False
        return results
    
    config = RuntimeConfig.from_dict(config_dict)
    sync_specs = config.all_sync_specs()
    notification_configs = parse_notification_args(
        config.notify_specs,
        notification_level=notification_level_from_state(
            config.notification_level,
            logger,
        ),
        strict_https=config.notification_strict_https,
        ca_file=config.notification_ca_file,
    )
    
    log_event(
        logger,
        "Loaded storage operation specs",
        sync_specs=len(sync_specs),
        backup_specs=len(config.backup_specs),
        scrub_specs=len(config.scrub_specs),
    )
    
    if not config.has_storage_ops():
        log_event(logger, "No storage operations configured")
        results["end_time"] = datetime.now().isoformat()
        return results
    
    # Pause/recovery and cadence state must all be valid before effects. A pause
    # does not remove scrub reports from the configuration used to guard mirrors.
    try:
        require_no_setup_recovery()
        paused = load_paused()
        sync_specs, scrub_specs = scheduled_specs(config, paused)
        if selection is not None:
            selection = validate_routine(selection)
            if selection not in configured_routines(config_dict, paused):
                raise ValueError("The selected storage routine changed")
            kind = selection["kind"]
            identifier = routine_identity(kind, selection["spec"])
            spec = next(spec for spec in getattr(config, SPEC_FIELDS[kind])
                        if routine_identity(kind, spec) == identifier)
            sync_specs, scrub_specs = ([], [spec]) if kind == "scrub" else ([spec], [])
        last_run = load_last_run()
    except (OSError, ValueError, RuntimeError) as exc:
        results['success'] = False
        results['error'] = str(exc)
        results['end_time'] = datetime.now().isoformat()
        log_event(logger, "Storage operations stopped", level=ERROR, error=str(exc))
        if notification_configs:
            send_operation_notification(results, notification_configs, logger,
                                        friendly_name=config.friendly_name)
        return results
    new_state = last_run.copy()
    baseline_time = time.time()
    full_scrubs_attempted: set[tuple[str, str]] = set()
    for spec in scrub_specs:
        if len(spec) == 4:
            scrub_op_id = get_scrub_op_id(spec[0], spec[1])
            if scrub_op_id not in last_run:
                new_state[scrub_op_id] = baseline_time
    
    # Calculate total operations for progress tracking
    total_syncs = sum(1 for spec in sync_specs if len(spec) >= 3 and (selection is not None or is_operation_due(last_run, get_sync_op_id(spec[0], spec[1]), spec[2])))
    total_scrubs = sum(1 for spec in scrub_specs if len(spec) == 4 and (selection is not None or is_operation_due(last_run, get_scrub_op_id(spec[0], spec[1]), spec[3], first_run_default=False)))
    total_parity = sum(
        1
        for spec in scrub_specs
        if len(spec) == 4 and is_operation_due(last_run, get_parity_op_id(spec[0], spec[1]), "daily")
    )
    
    # Log operation summary
    if total_syncs > 0 or total_scrubs > 0 or total_parity > 0:
        log_event(
            logger,
            "Operations due",
            syncs_due=total_syncs,
            scrubs_due=total_scrubs,
            parity_updates_due=total_parity,
        )
    else:
        log_event(logger, "No operations due at this time")
    
    # Execute syncs first (always run if due).  Starts are logged locally;
    # external targets receive the completion/failure summary only.
    for spec in sync_specs:
        if len(spec) < 3:
            log_event(logger, "Invalid sync spec", level=ERROR, spec=spec)
            results["syncs"].append({"spec": spec, "success": False, "error": "Invalid spec"})
            results["success"] = False
            continue
        
        source, destination, interval, *extra = spec
        op_id = get_sync_op_id(source, destination)
        
        if selection is None and not is_operation_due(last_run, op_id, interval):
            # Not due yet - log for visibility
            last_time = last_run.get(op_id)
            if last_time:
                elapsed = time.time() - last_time
                logger.debug(f"Skipping sync {source} -> {destination} ({interval}): ran {elapsed/3600:.1f}h ago")
            else:
                logger.debug(f"Skipping sync {source} -> {destination} ({interval}): never run")
            continue
        
        # Only lexical validation belongs in the controller. realpath,
        # directory, mount and findings I/O runs in the supervised namespace
        # worker so a silent network-filesystem outage cannot bypass its deadline.
        valid, error_msg = True, ""
        try:
            options = parse_backup_options(extra)
            validate_sync_paths(source, destination, resolve=False)
        except (OSError, ValueError, RuntimeError) as exc:
            valid, error_msg = False, str(exc)
        if not valid:
            log_event(logger, "Skipping sync", level=WARNING, source=source, destination=destination, error=error_msg)
            results["syncs"].append({
                "source": source,
                "destination": destination,
                "success": False,
                "error": error_msg,
                "skipped": True
            })
            results["success"] = False
            continue
        
        precautions = SyncPrecautions()
        success, message = run_sync(source, destination, logger, config=config,
                                    precautions=precautions, options=options,
                                    completed_before=op_id in last_run)
        warning = precautions.warning
        completed = success and not precautions.retry_required
        if warning:
            log_event(logger, "Sync completed with precautions", level=WARNING,
                      source=source, destination=destination, warning=warning)
        results["syncs"].append({
            "source": source,
            "destination": destination,
            "success": success,
            "message": message,
            "warning": warning,
            "completed": completed,
        })
        
        if completed:
            new_state[op_id] = time.time()
        if not success or not completed:
            results["success"] = False
        record_attempt(new_state, op_id, completed)
        save_last_run(new_state)
    
    # Execute full scrubs if due.  Long-running progress remains in the local
    # journal; the final summary contains the actionable result.
    for spec in scrub_specs:
        if len(spec) != 4:
            log_event(logger, "Invalid scrub spec", level=ERROR, spec=spec)
            results["scrubs"].append({"spec": spec, "success": False, "error": "Invalid spec"})
            results["success"] = False
            continue
        
        directory, database, redundancy, interval = spec
        op_id = get_scrub_op_id(directory, database)
        resolved_database = resolve_scrub_database_path(directory, database)
        
        if selection is None and not is_operation_due(last_run, op_id, interval, first_run_default=False):
            # Not due yet - log for visibility
            last_time = last_run.get(op_id)
            if last_time:
                elapsed = time.time() - last_time
                logger.debug(f"Skipping scrub {directory} ({interval}): ran {elapsed/86400:.1f}d ago")
            else:
                logger.debug(f"Skipping scrub {directory} ({interval}): never run (deferred until scheduled)")
            continue
        
        # The controller checks only scrub syntax. Mount and filesystem calls
        # run after launch in the deadline-supervised worker.
        try:
            from lib.setup_rules.storage import validate_scrub_specs

            validate_scrub_specs([list(spec)])
        except (OSError, ValueError, RuntimeError) as exc:
            error_msg = str(exc)
            log_event(logger, "Skipping scrub", level=WARNING, directory=directory, error=error_msg)
            results["scrubs"].append({
                "directory": directory,
                "success": False,
                "error": error_msg,
                "skipped": True
            })
            results["success"] = False
            continue
        
        full_scrubs_attempted.add((directory, resolved_database))
        warnings = []
        success, message, completed = run_scrub(
            directory, resolved_database, redundancy, verify=True, logger=logger, config=config,
            warnings=warnings,
        )
        results["scrubs"].append({
            "directory": directory,
            "database": resolved_database,
            "success": success,
            "message": message,
            "warning": "; ".join(warnings),
            "completed": completed,
            "full": True,
        })
        
        # A completed scan with damage must observe the configured interval,
        # while still reporting failure. Only incomplete scans need a retry.
        if completed:
            new_state[op_id] = time.time()
            new_state[get_parity_op_id(directory, database)] = new_state[op_id]
            record_attempt(new_state, get_parity_op_id(directory, database), True)
        record_attempt(new_state, op_id, completed)
        save_last_run(new_state)
        if not success:
            results["success"] = False
    
    # Execute parity updates daily for scrub specs (no start notification - fast operation)
    for spec in scrub_specs:
        if len(spec) != 4:
            continue
        
        directory, database, redundancy, interval = spec
        parity_op_id = get_parity_op_id(directory, database)
        resolved_database = resolve_scrub_database_path(directory, database)

        if ((directory, resolved_database) in full_scrubs_attempted
                or retry_delay_remaining(last_run, get_scrub_op_id(directory, database))):
            # A full scrub already updates parity; do not retry a failed one
            # in a mode that skips verification.
            continue
        
        if not is_operation_due(last_run, parity_op_id, "daily"):
            # Not due yet - log for visibility
            last_time = last_run.get(parity_op_id)
            if last_time:
                elapsed = time.time() - last_time
                logger.debug(f"Skipping parity update {directory} (daily): ran {elapsed/3600:.1f}h ago")
            else:
                logger.debug(f"Skipping parity update {directory} (daily): never run (deferred until scheduled)")
            continue
        
        try:
            from lib.setup_rules.storage import validate_scrub_specs

            validate_scrub_specs([list(spec)])
        except (OSError, ValueError, RuntimeError) as exc:
            error_msg = str(exc)
            log_event(logger, "Skipping parity update", level=WARNING, directory=directory, error=error_msg)
            results["parity_updates"].append({
                "directory": directory,
                "success": False,
                "error": error_msg,
                "skipped": True
            })
            results["success"] = False
            continue
        
        warnings = []
        success, message, completed = run_scrub(
            directory, resolved_database, redundancy, verify=False, logger=logger, config=config,
            warnings=warnings,
        )
        results["parity_updates"].append({
            "directory": directory,
            "database": resolved_database,
            "success": success,
            "message": message,
            "warning": "; ".join(warnings),
            "completed": completed,
        })
        
        if not success:
            results["success"] = False
        if completed:
            new_state[parity_op_id] = time.time()
        record_attempt(new_state, parity_op_id, completed)
        save_last_run(new_state)
    
    # Save updated state
    save_last_run(new_state)
    
    results["end_time"] = datetime.now().isoformat()
    
    # Send notification if configured and operations actually ran
    total_operations = len(results["syncs"]) + len(results["scrubs"]) + len(results["parity_updates"])
    if notification_configs and total_operations > 0:
        send_operation_notification(results, notification_configs, logger, 
                                   friendly_name=config.friendly_name)
    elif total_operations == 0:
        log_event(logger, "No operations executed - all tasks skipped", reason="not_due_or_validation_failed")
    
    return results


def send_operation_notification(results: dict, notification_configs: list, logger, 
                                friendly_name: str | None = None) -> None:
    """Send summary notification for operations."""
    success_count = sum(1 for s in results["syncs"]
                        if s.get("success") and s.get("completed", True))
    total_syncs = len(results["syncs"])
    
    scrub_success_count = sum(1 for s in results["scrubs"] if s.get("success"))
    total_scrubs = len(results["scrubs"])
    
    parity_success_count = sum(1 for s in results["parity_updates"] if s.get("success"))
    total_parity = len(results["parity_updates"])
    
    name_prefix = f"[{friendly_name}] " if friendly_name else ""
    
    if results["success"]:
        has_warnings = any(op.get("warning") for op in (*results["syncs"], *results["scrubs"], *results["parity_updates"]))
        status = "warning" if has_warnings else "good"
        subject = f"{name_prefix}Storage operations completed" + (" with warnings" if has_warnings else "")
    else:
        status = "error"
        subject = f"{name_prefix}Storage operations completed with errors"
    
    message = f"Syncs: {success_count}/{total_syncs}, Scrubs: {scrub_success_count}/{total_scrubs}, Parity updates: {parity_success_count}/{total_parity}"
    
    details = f"""Storage Operations Summary
==========================
Start: {results["start_time"]}
End: {results["end_time"]}

Sync Operations:
{format_operation_results(results["syncs"])}

Full Scrub Operations:
{format_operation_results(results["scrubs"])}

Parity Update Operations:
{format_operation_results(results["parity_updates"])}
"""
    if results.get('error'):
        details += f"\nOperations stopped: {results['error']}\n"
    
    try:
        send_notification_safe(
            notification_configs,
            subject=subject,
            job="storage-ops",
            status=status,
            message=message,
            details=details,
            logger=logger,
            event_type="storage.operations",
            state="success" if status == "good" else "firing",
            dedup_key="storage-ops:latest-run",
            delivery_policy="signal",
        )
    except Exception as e:
        log_event(logger, "Failed to send operation notification", level=ERROR, error=str(e))


def format_operation_results(operations: list) -> str:
    """Format operation results for notification."""
    if not operations:
        return "  None"
    
    lines = []
    for op in operations:
        success_mark = "✓" if op.get("success") else "✗"
        if op.get("success") and op.get("completed") is False:
            success_mark = "!"
        if op.get("skipped"):
            success_mark = "○"
        
        if "source" in op:
            name = f"{op['source']} -> {op['destination']}"
        elif "directory" in op:
            name = op['directory']
        else:
            name = str(op.get("spec", "unknown"))
        
        lines.append(f"  {success_mark} {name}")
        if op.get("error"):
            lines.append(f"    Error: {op['error']}")
        elif op.get("message"):
            lines.append(f"    {op['message']}")
        if op.get("warning"):
            lines.append(f"    Warning: {op['warning']}")
    
    return "\n".join(lines)


def main():
    """Main entry point."""
    # Use console output only (not syslog) since systemd captures stdout/stderr to journal
    # Using both would create duplicate log entries
    logger = get_service_logger('storage-ops', 'lock', use_syslog=False, console_output=True)
    
    # Load configuration for notifications
    config_dict = load_setup_config()
    notification_configs = []
    friendly_name = None
    if config_dict:
        notification_configs = notification_configs_from_state(config_dict, logger)
        friendly_name = config_dict.get('friendly_name')
    
    # Acquire lock (non-blocking) - if another instance is running, exit cleanly
    with OperationLock(LOCK_FILE) as lock:
        if not lock.acquire(blocking=False):
            log_event(logger, "Another storage-ops instance is already running, skipping this run")
        
            # Send notification about lock failure
            if notification_configs:
                name_prefix = f"[{friendly_name}] " if friendly_name else ""
                try:
                    send_notification_safe(
                        notification_configs,
                        subject=f"{name_prefix}Storage operations skipped",
                        job="storage-ops",
                        status="warning",
                        message="Another storage-ops instance is already running",
                        details="Cannot acquire lock - another instance is in progress",
                        logger=logger
                    )
                except Exception as e:
                    log_event(logger, "Failed to send lock failure notification", level=ERROR, error=str(e))
        
            return 0
    
        # Execute operations (individual start notifications sent for long-running operations)
        results = execute_storage_operations()
        
        # Return exit code based on success
        return 0 if results["success"] else 1


if __name__ == '__main__':
    sys.exit(main())

#!/usr/bin/env python3
"""Rsync wrapper with notification support for sync operations."""

from __future__ import annotations

import sys
import os
import subprocess
import re
import select
import codecs
import signal
import stat
import tempfile
import time
import json
from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from logging import ERROR, WARNING
from datetime import datetime
from typing import BinaryIO, TYPE_CHECKING

# Add lib directory to path
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '../..'))

from lib.logging_utils import get_service_logger, log_event
from lib.progress_utils import ProgressTracker, ProgressMessage
from lib.task_utils import (
    BackupOptions, configured_storage_mounts, create_directory,
    needs_mount_check, refuse_foreign_links, unavailable_sync_subtrees,
    validate_configured_storage_mounts, validate_sync_paths,
)
from lib.runtime_config import RuntimeConfig
from lib.validation import validate_filesystem_path
from sync.service_tools.restore_points import CopyFailed, create_restore_point, refuse_mirror_over_restore_points
from sync.service_tools.scrub_findings import QUARANTINE_DIR

if TYPE_CHECKING:
    from lib.config import SetupConfig

# Conversion constants
BYTES_TO_MB = 1024 * 1024

# Progress logging interval (seconds)
PROGRESS_LOG_INTERVAL = 30
RSYNC_TIMEOUT_SECONDS = 14400
SYNC_PREFLIGHT_TIMEOUT_SECONDS = 120
WORKER_REPORT_LIMIT = 8192
WORKER_SAMPLE_PATH_LIMIT = 128
RSYNC_STARTED_MARKER = '__BASALTWATER_RSYNC_STARTED__'


@dataclass
class SyncPrecautions:
    """Optional output collector; guarded partial syncs need a later retry."""

    warning: str = ""
    retry_required: bool = False


def _read_worker_report(stream: BinaryIO) -> SyncPrecautions:
    """Read a bounded, dedicated report, never rsync's ordinary output."""
    stream.seek(0)
    payload = stream.read(WORKER_REPORT_LIMIT + 1)
    if len(payload) > WORKER_REPORT_LIMIT:
        raise ValueError('Sync worker report exceeds size limit')
    report = json.loads(payload)
    if (not isinstance(report, dict)
            or set(report) != {'version', 'unavailable_count', 'sample', 'warning', 'retry_required'}
            or type(report['version']) is not int or report['version'] != 2
            or type(report['unavailable_count']) is not int or report['unavailable_count'] < 0
            or not isinstance(report['sample'], list)
            or len(report['sample']) != min(report['unavailable_count'], 5)
            or any(not isinstance(path, str) or not path or len(path) > WORKER_SAMPLE_PATH_LIMIT
                   for path in report['sample'])
            or not isinstance(report['warning'], str)
            or len(report['warning']) > WORKER_REPORT_LIMIT
            or type(report['retry_required']) is not bool
            or report['retry_required'] != bool(report['unavailable_count'])):
        raise ValueError('Invalid sync worker report')
    count = report['unavailable_count']
    warning = report['warning']
    if not warning and count:
        warning = (f"Preserved {count} subtree(s) on unavailable configured mounts: "
                   f"{', '.join(report['sample'])}; sync incomplete, retry needed")
    return SyncPrecautions(warning, report['retry_required'])


def _process_group_exists(process_group_id: int) -> bool:
    """Return whether the process group exists, failing closed if unobservable."""
    try:
        os.killpg(process_group_id, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def _wait_for_process_group_exit(process_group_id: int) -> None:
    """Keep the caller supervising until the worker process group is gone.

    ``killpg(..., 0)`` also sees zombies. That is intentionally conservative:
    an unreaped group member keeps the caller's storage-operation lease until
    the group is fully gone rather than guessing that teardown has completed.
    """
    while _process_group_exists(process_group_id):
        try:
            time.sleep(0.1)
        except KeyboardInterrupt:
            # Cleanup owns the retry lease; a second interrupt cannot release
            # it while a worker may still be touching the mirror.
            continue


@contextmanager
def _defer_cleanup_signals() -> Iterator[None]:
    """Defer interrupt and service-stop signals during mandatory teardown."""
    previous = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT, signal.SIGTERM})
    try:
        yield
    finally:
        # Pending signals are delivered only after process ownership is safe
        # to release. SIGKILL remains outside the process's control.
        signal.pthread_sigmask(signal.SIG_SETMASK, previous)


def _wait_for_process(process, *, timeout: float | None = None):
    """Wait through keyboard interrupts when teardown still owns the worker."""
    while True:
        try:
            return process.wait(timeout=timeout)
        except KeyboardInterrupt:
            continue


def _terminate_process_group(process) -> None:
    """Stop a timed-out worker and retain supervision until its group is gone."""
    def signal_group(sig: int) -> None:
        try:
            os.killpg(process.pid, sig)
        except ProcessLookupError:
            pass
        except OSError:
            # Permission or other signal errors do not prove exit. Continue
            # waiting below; never turn an unconfirmed stop into a retry.
            pass

    with _defer_cleanup_signals():
        signal_group(signal.SIGTERM)
        try:
            _wait_for_process(process, timeout=5)
        except subprocess.TimeoutExpired:
            pass
        signal_group(signal.SIGKILL)
        # SIGKILL cannot complete a task stuck in uninterruptible kernel I/O.
        # Do not release the storage-ops lock or record a retry while any
        # worker may still be traversing or mutating the mirror.
        _wait_for_process(process)
        _wait_for_process_group_exit(process.pid)


def _output_lines(process):
    """Drain worker and rsync output under separate supervised deadlines."""
    streams = {process.stdout: True, process.stderr: False}
    decoders = {stream: codecs.getincrementaldecoder("utf-8")(errors="replace") for stream in streams}
    pending = {stream: "" for stream in streams}
    # Keep preflight shorter than a normal transfer, while allowing tests and
    # operators to apply one smaller end-to-end budget to both phases.
    timeout = min(SYNC_PREFLIGHT_TIMEOUT_SECONDS, RSYNC_TIMEOUT_SECONDS)
    deadline = time.monotonic() + timeout
    rsync_started = False
    completed = False
    try:
        while streams:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                command = 'rsync preflight' if not rsync_started else 'rsync'
                raise subprocess.TimeoutExpired(command, timeout)
            readable, _, _ = select.select(list(streams), [], [], min(0.5, remaining))
            if not readable:
                yield True, ""
            for stream in readable:
                chunk = os.read(stream.fileno(), 65536)
                text = pending[stream] + decoders[stream].decode(chunk, final=not chunk)
                # rsync progress updates can use carriage returns instead of LF.
                lines = text.replace("\r", "\n").split("\n")
                pending[stream] = lines.pop()
                for line in lines:
                    if not rsync_started and not streams[stream] and line == RSYNC_STARTED_MARKER:
                        rsync_started = True
                        timeout = RSYNC_TIMEOUT_SECONDS
                        deadline = time.monotonic() + timeout
                        continue
                    yield streams[stream], line
                if not chunk or len(pending[stream]) >= 65536:
                    if pending[stream]:
                        yield streams[stream], pending[stream]
                    pending[stream] = ""
                if not chunk:
                    del streams[stream]
        process.wait(timeout=max(0, deadline - time.monotonic()))
        if _process_group_exists(process.pid):
            # A clean leader exit is not enough if a receiver or other worker
            # remains after closing its pipes. Stop and reap the residual group
            # before reporting a result that could make a retry eligible.
            _terminate_process_group(process)
            completed = True
            # A failed leader has already explained why. Keep its message.
            if process.returncode == 0:
                raise subprocess.CalledProcessError(
                    1, 'rsync', stderr='Rsync leader exited while worker descendants remained',
                )
        completed = True
    finally:
        try:
            if not completed:
                # Rsync and its receiver share the private process group. A
                # reaped leader alone does not prove its descendants are gone.
                _terminate_process_group(process)
        finally:
            process.stdout.close()
            process.stderr.close()


def _protected_paths(source: str, destination: str, paths: tuple[str, ...]) -> tuple[str, ...]:
    """Preserve a conflicting ancestor when a descendant cannot be excluded alone."""
    protected: dict[str, None] = {}
    for path in paths:
        validate_filesystem_path(path)
        if os.path.isabs(path) or path in ('', '.') or '..' in path.split('/'):
            raise ValueError(f"Expected a relative sync exclusion: {path}")
        path = os.path.normpath(path)
        components = path.split('/')
        for depth in range(1, len(components)):
            ancestor = '/'.join(components[:depth])
            conflict = False
            for endpoint in (source, destination):
                try:
                    mode = os.lstat(os.path.join(endpoint, ancestor)).st_mode
                except FileNotFoundError:
                    continue
                if not stat.S_ISDIR(mode):
                    conflict = True
                    break
            if conflict:
                path = ancestor
                break
        protected[path] = None
    return tuple(protected)


def _skipped_names(include_git: bool) -> list[str]:
    """Names left out at any depth."""
    return [*([] if include_git else ['.git']), '.rsync-partial', QUARANTINE_DIR]


def _copy_new_conflicts(source: str, destination: str, protected: tuple[str, ...],
                        include_git: bool = False) -> tuple[str, ...]:
    """Skip source directories blocked by existing destination files or links."""
    excluded = set(protected)
    conflicts: list[str] = []

    def fail(error: OSError) -> None:
        raise error

    for root, dirs, _files in os.walk(source, onerror=fail):
        for name in list(dirs):
            relative = os.path.relpath(os.path.join(root, name), source)
            # Pruning each excluded ancestor also avoids walking unavailable
            # nested mounts while preparing conservative copy mode.
            if relative in excluded or name in _skipped_names(include_git):
                dirs.remove(name)
                continue
            try:
                source_mode = os.lstat(os.path.join(root, name)).st_mode
                destination_mode = os.lstat(os.path.join(destination, relative)).st_mode
            except FileNotFoundError:
                dirs.remove(name)  # A wholly new subtree has no conflicts.
                continue
            if stat.S_ISDIR(source_mode) and not stat.S_ISDIR(destination_mode):
                conflicts.append(relative)
                dirs.remove(name)
    return tuple(conflicts)


@contextmanager
def _rsync_command(source: str, destination: str, excluded_paths: tuple[str, ...],
                   copy_new_only: bool, *, include_git: bool = False,
                   links: list[str] | None = None) -> Iterator[tuple[list[str], BinaryIO | None]]:
    """Build filters inside the pinned mount view and retain them through exec.

    The command copies its working directory, so run it from inside the source.
    ``links`` selects a new restore point instead of a mirror: the destination
    starts empty and unchanged files become hard links into those directories.
    """
    # An empty destination has no conflicting ancestors of its own.
    protected_paths = _protected_paths(source, source if links is not None else destination, excluded_paths)
    options = ['--partial-dir=.rsync-partial']
    if links is not None:
        options.extend(f'--link-dest={link}' for link in links)
    elif not copy_new_only:
        options.extend(['--delete', '--delete-delay'])
    else:
        options.append('--ignore-existing')
        protected_paths += _copy_new_conflicts(source, destination, protected_paths, include_git)
    with tempfile.TemporaryFile() as filters:
        if protected_paths:
            for path in protected_paths:
                if any(char in path for char in '*?['):
                    path = re.sub(r'([\\*?\[])', r'\\\1', path)
                filters.write(os.fsencode('/' + path) + b'\0')
            filters.flush()
            filters.seek(0)
            options.extend(['--from0', '--exclude-from=-'])
        yield [
            '/usr/bin/rsync', '-av', *options, '--partial',
            *(f'--exclude={name}' for name in _skipped_names(include_git)),
            '--info=progress2', '--stats', '--',
            './', f'{destination}/',
        ], filters if protected_paths else None


def _write_worker_report(descriptor: int, unavailable: tuple[str, ...], warning: str) -> None:
    """Write the bounded report that is kept separate from rsync output."""
    if unavailable and not warning:
        warning = (f"Preserved {len(unavailable)} subtree(s) on unavailable configured mounts: "
                   f"{', '.join(unavailable[:5])}; sync incomplete, retry needed")
    report = json.dumps({
        'version': 2,
        'unavailable_count': len(unavailable),
        'sample': [path[:WORKER_SAMPLE_PATH_LIMIT] for path in unavailable[:5]],
        # JSON escaping can expand each code point substantially.
        # Keep human detail bounded without truncating actual filters.
        'warning': warning[:512] + ('…' if len(warning) > 512 else ''),
        'retry_required': bool(unavailable),
    }, ensure_ascii=False).encode('utf-8')
    if len(report) > WORKER_REPORT_LIMIT:
        raise ValueError('Sync worker report exceeds size limit')
    with os.fdopen(descriptor, 'wb') as stream:
        stream.write(report)


def _mark_copy_started() -> None:
    """Tell the supervisor to switch from the preflight to the copy deadline."""
    os.write(2, (RSYNC_STARTED_MARKER + '\n').encode('ascii'))


def _add_restore_point(source: str, destination: str, options: BackupOptions,
                       excluded: tuple[str, ...], *, expire: bool) -> str:
    """Copy into a new restore point and return a warning, or an empty string."""
    def copy(target: str, links: list[str]) -> int:
        with _rsync_command(source, target, excluded, False, include_git=options.include_git,
                            links=links) as (command, filters):
            return subprocess.run(command, stdin=filters or subprocess.DEVNULL, check=False).returncode

    # Expiring an earlier restore point can take as long as copying.
    _mark_copy_started()
    return create_restore_point(destination, options.keep, copy, skipped=excluded, expire=expire)


def _enter_source(source: str, destination: str) -> str:
    """Work from inside the source and return the real destination.

    Once the worker is inside, nobody can replace the source during the copy.
    Rsync refuses a destination behind a link that another account owns, so
    check where both paths lead and give it the directory itself.
    """
    descriptor = os.open(source, os.O_PATH | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        os.fchdir(descriptor)
    finally:
        os.close(descriptor)
    refuse_foreign_links(source, os.getcwd(), 'x')
    resolved = existing = os.path.realpath(destination)
    destination = os.path.abspath(destination)
    while not os.path.lexists(destination):
        destination, existing = os.path.dirname(destination), os.path.dirname(existing)
    refuse_foreign_links(destination, existing, 'w')
    return resolved


def _mount_worker(report_fd: int) -> int:
    """Validate and exec only after unshare has detached mount propagation."""
    try:
        request = json.load(sys.stdin)
        if os.readlink('/proc/self/ns/mnt') == os.readlink(f'/proc/{os.getppid()}/ns/mnt'):
            raise RuntimeError('Sync worker requires a new private mount namespace')
        mountpoints: set[str] = set()
        with open('/proc/self/mountinfo', encoding='utf-8') as mounts:
            for line in mounts:
                mount, filesystem = line.split(' - ', 1)
                fields = mount.split()
                optional = fields[6:]
                if any(field.startswith(('shared:', 'master:', 'propagate_from:')) for field in optional):
                    raise RuntimeError('Sync worker mount propagation is not private')
                if filesystem.split()[0] != 'autofs':
                    # mountinfo escapes whitespace and backslashes in paths.
                    mountpoints.add(re.sub(r'\\([0-7]{3})', lambda match: chr(int(match[1], 8)), fields[4]))
        if not mountpoints:
            raise RuntimeError('Cannot verify private mount table')
        mounted_roots = frozenset(mountpoints)

        source, destination = request['source'], request['destination']
        options = BackupOptions(keep=request['keep'], include_git=request['include_git'])
        config = RuntimeConfig.from_dict({
            'storage_mounts': [['', root] for root in request['mounts']],
            'smb_mounts': [[root] for root in request['smb_mounts']],
            'scrub_specs': request['scrub_specs'],
        })
        validate_sync_paths(source, destination)
        for path, label in ((source, 'source'), (destination, 'destination')):
            validate_configured_storage_mounts(path, config, mounted_roots=mounted_roots)
            resolved = os.path.realpath(path)
            needs_mount = needs_mount_check(path, config) or needs_mount_check(resolved, config)
            if needs_mount and not any(root != '/' and os.path.commonpath([resolved, root]) == root
                                       for root in mounted_roots):
                raise RuntimeError(f'Required {label} mount is unavailable: {path}')
        if not os.path.isdir(source):
            raise ValueError(f'Sync source is not an existing directory: {source}')

        from sync.service_tools.storage_ops import SyncIntegrity, validate_sync_integrity
        if request['check_integrity']:
            integrity = validate_sync_integrity(
                source, destination, config, mounted_roots=mounted_roots,
                restore_points=bool(options.keep),
            )
        else:
            integrity = SyncIntegrity()
        unavailable = (integrity.mount_excluded_paths if request['check_integrity'] else
                       unavailable_sync_subtrees(source, destination, config,
                                                 mounted_roots=mounted_roots))

        if request['completed_before'] and not os.path.isdir(destination):
            raise RuntimeError(f'{destination} is missing, although an earlier run completed. '
                               'Attach its disk, or create the directory to start again')
        if unavailable:
            print(f'Preserving unavailable mount subtrees: {", ".join(unavailable[:5])}', file=sys.stderr)
        excluded = tuple(dict.fromkeys([*request['excluded_paths'], *integrity.excluded_paths,
                                        *unavailable]))
        copy_new_only = request['copy_new_only'] or integrity.copy_new_only
        destination = _enter_source(source, destination)
        if options.keep:
            warning = _add_restore_point(source, destination, options, excluded,
                                         expire=not (copy_new_only or unavailable))
            _write_worker_report(report_fd, unavailable, '; '.join(filter(None, (integrity.warning, warning))))
            return 0
        refuse_mirror_over_restore_points(source, destination)
        create_directory(os.path.dirname(destination))
        with _rsync_command(source, destination, excluded, copy_new_only,
                            include_git=options.include_git) as (command, filters):
            # The report closes before exec replaces this process.
            _write_worker_report(report_fd, unavailable, integrity.warning)
            # No extra supervisor: rsync retains the parent's private session,
            # pipes and deadline, and this namespace for its entire traversal.
            if filters is not None:
                # JSON has been fully consumed. Rsync closes nonstandard FDs
                # during startup, so give it the anonymous NUL filters on stdin.
                os.dup2(filters.fileno(), 0)
            _mark_copy_started()
            os.execv(command[0], command)
    except CopyFailed as exc:
        print(f'{exc}. The next attempt reuses the files already copied.', file=sys.stderr)
        return exc.returncode if exc.returncode > 0 else 1
    except Exception as exc:
        print(f'Sync mount worker refused to run: {exc}', file=sys.stderr)
        return 1
    return 0


def _start_rsync(source: str, destination: str, config: SetupConfig | RuntimeConfig,
                 excluded_paths: tuple[str, ...], copy_new_only: bool,
                 completed_before: bool, check_integrity: bool, options: BackupOptions,
                 report: BinaryIO) -> subprocess.Popen[str]:
    """Transfer declarations, never credentials, to a namespace-isolated worker."""
    request = {
        'source': source, 'destination': destination,
        'mounts': configured_storage_mounts(config),
        'smb_mounts': [spec[0] for spec in getattr(config, 'smb_mounts', None) or []],
        'scrub_specs': [list(spec) for spec in getattr(config, 'scrub_specs', None) or []],
        'completed_before': completed_before,
        'excluded_paths': excluded_paths, 'copy_new_only': copy_new_only,
        'check_integrity': check_integrity,
        'keep': options.keep, 'include_git': options.include_git,
    }
    # A regular anonymous file avoids argv limits and pipe writes that could
    # block outside the output reader's deadline for large exclusion reports.
    with tempfile.TemporaryFile(mode='w+', encoding='utf-8') as stream:
        json.dump(request, stream)
        stream.seek(0)
        try:
            return subprocess.Popen(
                ['/usr/bin/unshare', '--mount', '--propagation', 'private', '--',
                 sys.executable, '-u', os.path.abspath(__file__), '--mount-worker', str(report.fileno())],
                stdin=stream, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, start_new_session=True, bufsize=1,
                pass_fds=(report.fileno(),),
            )
        except OSError as exc:
            raise RuntimeError('Cannot start private mount namespace; sync requires '
                               'util-linux unshare and CAP_SYS_ADMIN (normally root)') from exc


def run_rsync_with_notifications(
    source: str, destination: str, suppress_notifications: bool = False, *,
    excluded_paths: tuple[str, ...] = (), copy_new_only: bool = False,
    config: SetupConfig | RuntimeConfig | None = None,
    completed_before: bool = False,
    check_integrity: bool = False,
    precautions: SyncPrecautions | None = None,
    options: BackupOptions = BackupOptions(),
) -> int:
    """Run rsync and send notifications on completion or failure.
    
    Args:
        source: Source directory
        destination: Destination directory
        suppress_notifications: If True, skip sending notifications (caller will handle)
        excluded_paths: Literal paths relative to the mirror root to preserve on both sides
        copy_new_only: Add new files without replacing or deleting existing destination data
        config: Current declarations for setup/runtime; None strictly loads saved state
        completed_before: Refuse a missing destination, which usually means a detached disk
        check_integrity: Read scrub findings inside the supervised private worker
        precautions: Optional collector for worker warnings and incomplete mount coverage
        options: Restore points to keep and whether to copy ``.git``

    Returns:
        Exit code (0 for success, non-zero for failure)
    """
    logger = get_service_logger('sync', 'operations', use_syslog=False, console_output=True)
    
    # Load notification configs from machine state
    notification_configs = []
    friendly_name = None
    if not suppress_notifications:
        try:
            from lib.machine_state import load_setup_config
            from lib.notifications import notification_configs_from_state
            setup_config = load_setup_config()
            if setup_config:
                notification_configs = notification_configs_from_state(setup_config, logger)
                friendly_name = setup_config.get('friendly_name')
        except (ImportError, OSError, ValueError, KeyError, TypeError) as e:
            log_event(logger, "Failed to load notification configs", level=WARNING, error=str(e))
    
    log_event(logger, "Starting sync", source=source, destination=destination)
    start_time = datetime.now()
    
    # Initialize progress tracker
    progress_tracker = ProgressTracker(interval_seconds=PROGRESS_LOG_INTERVAL, logger=logger)
    
    # Track progress stats
    current_files = 0
    current_bytes = 0
    total_files = 0
    total_bytes = 0
    percent_done = 0
    
    report = None
    if precautions is None:
        precautions = SyncPrecautions()
    precautions.warning, precautions.retry_required = "", False
    try:
        if config is None:
            from lib.machine_state import load_setup_config
            saved_config = load_setup_config()
            if saved_config is None:
                raise RuntimeError('Saved setup configuration is required for standalone sync mount guards')
            config = RuntimeConfig.from_dict(saved_config)
        # Controller checks remain lexical. realpath(), directory checks and
        # all declared-mount metadata access run under the worker deadline.
        validate_sync_paths(source, destination, resolve=False)
        report = tempfile.TemporaryFile()
        process = _start_rsync(source, destination, config, excluded_paths, copy_new_only,
                               completed_before, check_integrity, options, report)
        
        # Collect output for stats parsing
        stdout_lines = deque(maxlen=4096)
        stderr_lines = deque(maxlen=256)
        
        # Read output in real-time and log progress periodically
        for is_stdout, line in _output_lines(process):
            if line:
                if is_stdout:
                    stdout_lines.append(line.rstrip('\n'))
                    
                    # Parse progress2 format:
                    # "  1,234,567  45%  123.45MB/s    0:00:12"
                    # or with xfr#: "  1,234,567  45%  123.45MB/s    0:00:12  (xfr#9, to-chk=1234/5678)"
                    if '%' in line and 'B/s' in line:
                        try:
                            # Extract percentage
                            percent_match = re.search(r'(\d+)%', line)
                            if percent_match:
                                percent_done = int(percent_match.group(1))
                            
                            # Extract transferred bytes (first number before %)
                            bytes_match = re.search(r'^\s*([\d,]+)', line)
                            if bytes_match:
                                current_bytes = int(bytes_match.group(1).replace(',', ''))
                            
                            # Extract transfer count from (xfr#N, ...)
                            xfr_match = re.search(r'xfr#(\d+)', line)
                            if xfr_match:
                                current_files = int(xfr_match.group(1))
                            
                            # Extract to-check info: "to-chk=current/total"
                            chk_match = re.search(r'to-chk=(\d+)/(\d+)', line)
                            if chk_match:
                                remaining, total = chk_match.groups()
                                total_files = int(total)
                                # current_files can be calculated as total - remaining
                                if current_files == 0:  # Only use if xfr# not available
                                    current_files = total_files - int(remaining)
                        except (ValueError, AttributeError):
                            pass
                else:
                    stderr_lines.append(line.rstrip('\n'))
            
            # Log progress periodically using progress tracker
            if progress_tracker.should_log():
                msg = ProgressMessage("Progress").add_percentage(percent_done)
                
                if total_files > 0:
                    msg.add_files(current_files, total_files)
                elif current_files > 0:
                    msg.add_files(current_files)
                
                if current_bytes > 0:
                    msg.add_bytes(current_bytes)
                
                msg.add_duration(progress_tracker.get_elapsed_seconds())
                progress_tracker.force_log(msg.build())
        
        # Get exit code
        returncode = process.returncode
        
        if returncode != 0:
            # Rsync failed
            stderr_output = '\n'.join(stderr_lines)
            stdout_output = '\n'.join(stdout_lines)
            if 'unshare:' in stderr_output:
                stderr_output += ('\nPrivate mount namespace unavailable; sync refused. '
                                  'Requires CAP_SYS_ADMIN (normally root); check container/service restrictions.')
            raise subprocess.CalledProcessError(
                returncode, 
                'rsync', 
                output=stdout_output, 
                stderr=stderr_output
            )
        worker_precautions = _read_worker_report(report)
        precautions.warning = worker_precautions.warning
        precautions.retry_required = worker_precautions.retry_required
        if precautions.warning:
            log_event(logger, 'Sync completed with precautions', level=WARNING, warning=precautions.warning)
        if stderr_lines:
            log_event(logger, 'Sync worker warnings', level=WARNING, stderr='\n'.join(stderr_lines))
        
        duration = (datetime.now() - start_time).total_seconds()
        
        # Parse rsync stats for final summary
        stdout_output = '\n'.join(stdout_lines)
        files_transferred = 0
        total_size = 0
        
        for line in stdout_lines:
            if 'Number of files transferred:' in line or 'Number of regular files transferred:' in line:
                try:
                    files_transferred = int(line.split(':')[1].strip().replace(',', ''))
                except (IndexError, ValueError):
                    pass
            elif 'Total file size:' in line:
                try:
                    size_str = line.split(':')[1].strip().split()[0].replace(',', '')
                    total_size = int(size_str)
                except (IndexError, ValueError):
                    pass
        
        # Log final summary
        log_event(
            logger,
            "Sync completed",
            source=source,
            destination=destination,
            files_transferred=files_transferred,
            total_mb=total_size // BYTES_TO_MB,
            duration_seconds=f"{duration:.1f}",
        )
        
        # Send success notification
        if notification_configs:
            try:
                from lib.notifications import send_notification_safe
                name_prefix = f"[{friendly_name}] " if friendly_name else ""
                message = f"Synced {files_transferred} files"
                if total_size > 0:
                    message += f" ({total_size // BYTES_TO_MB} MB)"
                message += f" in {duration:.1f}s"
                
                details = f"""Sync Summary:
Source: {source}
Destination: {destination}
Files transferred: {files_transferred}
Total size: {total_size // BYTES_TO_MB} MB
Duration: {duration:.1f}s
"""
                if precautions.warning:
                    details += f"\nWarning: {precautions.warning}\n"
                
                send_notification_safe(
                    notification_configs,
                    subject=f"{name_prefix}Sync completed with warnings" if precautions.warning else f"{name_prefix}Success: Sync completed",
                    job="sync",
                    status="warning" if precautions.warning else "good",
                    message=message,
                    details=details,
                    logger=logger,
                    event_type="sync.completed",
                    state="firing" if precautions.warning else "success",
                    dedup_key=f"sync:{source}:{destination}",
                    delivery_policy="signal",
                )
            except Exception as e:
                log_event(logger, "Failed to send success notification", level=ERROR, error=str(e))
        
        return 0
        
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
        returncode = 124 if isinstance(e, subprocess.TimeoutExpired) else e.returncode
        duration = (datetime.now() - start_time).total_seconds()
        log_event(
            logger,
            "Sync failed",
            level=ERROR,
            source=source,
            destination=destination,
            duration_seconds=f"{duration:.1f}",
            exit_code=returncode,
        )
        error_output = e.stderr or e.output or str(e)
        log_event(logger, "Rsync error output", level=ERROR, stderr=error_output)
        
        # Send error notification
        if notification_configs:
            try:
                from lib.notifications import send_notification_safe
                name_prefix = f"[{friendly_name}] " if friendly_name else ""
                error_msg = e.stderr or e.stdout or str(e)
                send_notification_safe(
                    notification_configs,
                    subject=f"{name_prefix}Error: Sync failed",
                    job="sync",
                    status="error",
                    message=f"Sync failed: {source} -> {destination}",
                    details=f"Error:\n{error_msg}",
                    logger=logger,
                    event_type="sync.failed",
                    state="firing",
                    dedup_key=f"sync:{source}:{destination}",
                )
            except Exception as notify_error:
                log_event(logger, "Failed to send failure notification", level=ERROR, error=str(notify_error))
        
        return returncode
    
    except Exception as e:
        duration = (datetime.now() - start_time).total_seconds()
        log_event(
            logger,
            "Sync failed with unexpected error",
            level=ERROR,
            source=source,
            destination=destination,
            duration_seconds=f"{duration:.1f}",
            error=str(e),
        )
        
        # Send error notification
        if notification_configs:
            try:
                from lib.notifications import send_notification_safe
                name_prefix = f"[{friendly_name}] " if friendly_name else ""
                send_notification_safe(
                    notification_configs,
                    subject=f"{name_prefix}Error: Sync failed",
                    job="sync",
                    status="error",
                    message=f"Sync failed with unexpected error: {source} -> {destination}",
                    details=str(e),
                    logger=logger,
                    event_type="sync.failed",
                    state="firing",
                    dedup_key=f"sync:{source}:{destination}",
                )
            except Exception as notify_error:
                log_event(logger, "Failed to send failure notification", level=ERROR, error=str(notify_error))
        
        return 1
    finally:
        if report is not None:
            report.close()


def main():
    """Main entry point."""
    if len(sys.argv) == 3 and sys.argv[1] == '--mount-worker':
        return _mount_worker(int(sys.argv[2]))
    if len(sys.argv) != 3:
        print("Usage: sync_rsync.py <source> <destination>")
        return 1
    
    source = sys.argv[1]
    destination = sys.argv[2]
    
    return run_rsync_with_notifications(source, destination)


if __name__ == '__main__':
    sys.exit(main())

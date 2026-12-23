"""Protected, bounded host capacity shared by build producers."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import ast
import fcntl
import grp
import os
from pathlib import Path
import stat
import subprocess
import time

from lib.remote_utils import run
from lib.setup_directories import directory_fd

DIRECTORY = "/var/lib/basaltwater-build-coordinator"
GROUP = "basaltwater-builds"
LOCK = DIRECTORY + "/slot.lock"
WAIT_SECONDS = 60
RECOVERY_SERVICE = "basaltwater-build-capacity.service"
INTERRUPTED_LEASE = b"Build lease interrupted; inspect processes before clearing this marker\n"
_LEASE_RECOVERY_PREFIX = b"basaltwater-lease-recovery:"
_DRAIN_LIMIT = 128
_MAINTENANCE = ContextVar("basaltwater_build_maintenance", default=False)


class CoordinatorBusy(RuntimeError):
    """Capacity is held or explicitly drained; queued work must remain queued."""


def reject_active_legacy_worker(root: Path = Path("/")) -> None:
    """Refuse source replacement while an uncoordinated worker can build.

    A coordinator installed by another producer does not upgrade the worker.
    Inspect installed code without importing it, and fail closed on uncertain
    systemd observations. Administrators must finish jobs and stop old intake.
    """
    unit = root / "etc/systemd/system/basaltwater-build-host.service"
    enrollment = root / "etc/basaltwater/build-host"
    if not (os.path.lexists(unit) or os.path.lexists(enrollment)):
        return
    coordinated = False
    try:
        tree = ast.parse((root / "opt/basaltwater/common/service_tools/build_host.py").read_text(encoding="utf-8"))
        worker = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "run_worker")
        imports_slot = any(isinstance(node, ast.ImportFrom) and node.module == "lib.builds.coordinator"
                           and any(alias.name == "host_slot" and alias.asname is None for alias in node.names)
                           for node in ast.walk(worker))
        leased_execution = any(
            isinstance(node, ast.With)
            and any(isinstance(item.context_expr, ast.Call)
                    and isinstance(item.context_expr.func, ast.Name)
                    and item.context_expr.func.id == "host_slot" for item in node.items)
            and any(isinstance(call, ast.Call) and isinstance(call.func, ast.Name)
                    and call.func.id == "run_next" for call in ast.walk(node))
            for node in ast.walk(worker)
        )
        coordinated = imports_slot and leased_execution and os.path.lexists(root / LOCK.lstrip("/"))
    except (OSError, UnicodeError, SyntaxError, StopIteration):
        pass
    if coordinated:
        return
    try:
        result = run(["systemctl", "show", "basaltwater-build-host.service",
                      "--property=LoadState,ActiveState", "--no-pager"],
                     check=False, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError("Cannot confirm legacy managed build-host worker is stopped; source unchanged") from exc
    properties = dict(line.split("=", 1) for line in (result.stdout or "").splitlines() if "=" in line)
    if (result.returncode != 0 or properties.get("LoadState") not in {"loaded", "not-found"}
            or properties.get("ActiveState") not in {"inactive", "failed"}):
        raise RuntimeError(
            "Finish builds and stop the legacy managed build-host worker before upgrading; "
            "worker activity is active or uncertain; see docs/services/build-operations.md"
        )


def _directory():
    return directory_fd(DIRECTORY)


def open_slot() -> int:
    """Open the existing immutable lock inode; never create it as a worker."""
    with _directory() as directory:
        info = os.fstat(directory)
        if info.st_uid != 0 or stat.S_IMODE(info.st_mode) != 0o755:
            raise ValueError("Unsafe build coordinator directory")
        descriptor = os.open("slot.lock", os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    try:
        info = os.fstat(descriptor)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_nlink != 1
                or info.st_gid != grp.getgrnam(GROUP).gr_gid or stat.S_IMODE(info.st_mode) != 0o660):
            raise ValueError("Unsafe build coordinator lock")
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


def ensure_coordinator() -> None:
    """Install root-owned capacity state without replacing an active inode."""
    if os.geteuid() != 0:
        raise PermissionError("Coordinator installation requires root")
    try:
        group = grp.getgrnam(GROUP)
    except KeyError:
        run(["groupadd", "--system", GROUP])
        group = grp.getgrnam(GROUP)
    with directory_fd(DIRECTORY, create=True, mode=0o755) as directory:
        info = os.fstat(directory)
        if info.st_uid != 0 or info.st_mode & 0o022:
            raise ValueError("Unsafe build coordinator directory")
        os.fchmod(directory, 0o755)
        descriptor = os.open("slot.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
                             0o660, dir_fd=directory)
        try:
            info = os.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_nlink != 1:
                raise ValueError("Unsafe build coordinator lock")
            os.fchown(descriptor, 0, group.gr_gid)
            os.fchmod(descriptor, 0o660)
        finally:
            os.close(descriptor)
    from lib.unit_transaction import replace_units

    replace_units({RECOVERY_SERVICE: """[Unit]
Description=Recover confirmed reboot drain before Basaltwater builds
After=local-fs.target

[Service]
Type=oneshot
ExecStart=/usr/bin/python3 -I /opt/basaltwater/common/service_tools/build_capacity_recovery.py
User=root
Group=root
WorkingDirectory=/
UMask=0077
RemainAfterExit=yes

[Install]
WantedBy=multi-user.target
"""}, activate=(RECOVERY_SERVICE,))


def drained() -> bool:
    """Any drain entry, including malformed state, refuses admission."""
    with _directory() as directory:
        try:
            os.stat("drain", dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            return False
        return True


@contextmanager
def host_slot(*, blocking: bool = False, mark_work: bool = True):
    """Acquire capacity; callers deferring the marker must set it before work."""
    descriptor = open_slot()
    deadline = time.monotonic() + (WAIT_SECONDS if blocking else 0)
    try:
        while True:
            if drained():
                raise CoordinatorBusy("Build host is drained")
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise CoordinatorBusy("Build host capacity unavailable") from None
                time.sleep(0.2)
        if drained():
            raise CoordinatorBusy("Build host is drained")
        if os.fstat(descriptor).st_size:
            raise ValueError("Build capacity requires administrator recovery")
        if mark_work:
            mark_slot(descriptor)
        yield descriptor
        if os.fstat(descriptor).st_size:
            clear_slot(descriptor)
    finally:
        os.close(descriptor)


def mark_slot(descriptor: int) -> None:
    """Persist uncertainty before work: a process death must not free capacity."""
    if os.pwrite(descriptor, INTERRUPTED_LEASE, 0) != len(INTERRUPTED_LEASE):
        raise OSError("Could not persist the interrupted build lease marker")
    os.fsync(descriptor)


def clear_slot(descriptor: int) -> None:
    """Release durable capacity only after the producer confirms cleanup."""
    os.ftruncate(descriptor, 0)
    os.fsync(descriptor)


@contextmanager
def _open_drain(*, create: bool = False):
    with _directory() as directory:
        flags = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
        descriptor = os.open("drain", flags | (os.O_CREAT if create else 0), 0o600, dir_fd=directory)
        try:
            info = os.fstat(descriptor)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0
                    or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != 0o600):
                raise ValueError("Unsafe build drain marker")
            if create:
                os.fsync(directory)
            yield descriptor
        finally:
            os.close(descriptor)


def _assert_builder_work_settled() -> None:
    from common.service_tools.build_host import load_config
    from lib.builds.jobs import BuildJobStore
    from lib.builds.worker import _KnownFailure, _private_root

    try:
        roots = load_config()["roots"]
        store = BuildJobStore(os.path.join(roots["state"], "jobs.json"))
        with store.worker(), _private_root(roots["scratch"]) as (_path, descriptor):
            ledger, _size = store.capacity_snapshot()
            if any(job["state"] == "running" for job in ledger["jobs"].values()):
                raise ValueError("A managed build still has a running claim; inspect the builder job ledger")
            with os.scandir(descriptor) as entries:
                if next(entries, None) is not None:
                    raise ValueError("Managed build scratch is not empty; inspect the interrupted build")
    except _KnownFailure:
        raise ValueError("The managed builder's protected roots could not be verified") from None


def arm_interrupted_lease_recovery() -> None:
    """Authorize recovery of a drained, settled lease after a confirmed reboot."""
    from lib.maintenance_lock import _local_boot_id

    if os.geteuid() != 0:
        raise PermissionError("Build capacity recovery requires root")
    slot = open_slot()
    try:
        try:
            fcntl.flock(slot, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise CoordinatorBusy("Build host capacity is still held") from None
        if os.pread(slot, len(INTERRUPTED_LEASE) + 1, 0) != INTERRUPTED_LEASE:
            raise ValueError("Expected a recognized interrupted build lease")
        with _open_drain() as drain:
            intent = _LEASE_RECOVERY_PREFIX + _local_boot_id().encode("ascii") + b"\n"
            previous = os.pread(drain, _DRAIN_LIMIT + 1, 0)
            if previous and previous != intent:
                raise ValueError("The current drain already records a pending operation")
            _assert_builder_work_settled()
            if os.pwrite(drain, intent, 0) != len(intent):
                raise OSError("Could not persist build lease recovery intent")
            os.fsync(drain)
    finally:
        os.close(slot)


def _recover_armed_lease(slot: int, drain: int) -> None:
    from lib.maintenance_lock import _local_boot_id
    from uuid import UUID

    content = os.pread(drain, _DRAIN_LIMIT + 1, 0)
    if not content.startswith(_LEASE_RECOVERY_PREFIX):
        raise ValueError("Pending reboot or uncertain drain requires cancellation or boot recovery before setup")
    recorded = content.removeprefix(_LEASE_RECOVERY_PREFIX).decode("ascii").removesuffix("\n")
    if str(UUID(recorded)) != recorded or not content.endswith(b"\n"):
        raise ValueError("Invalid interrupted lease recovery boot ID")
    if recorded == _local_boot_id():
        raise ValueError("Reboot this builder before retrying setup to finish interrupted lease recovery")
    if os.pread(slot, len(INTERRUPTED_LEASE) + 1, 0) not in {b"", INTERRUPTED_LEASE}:
        raise ValueError("Interrupted build lease changed after recovery was armed")
    _assert_builder_work_settled()
    clear_slot(slot)
    # Keep the drain entry throughout setup, including a runtime handoff.
    os.ftruncate(drain, 0)
    os.fsync(drain)


@contextmanager
def maintenance(*, release_drain: bool = True):
    """Drain before capacity; runtime activation retains it until setup finishes."""
    if os.geteuid() != 0:
        raise PermissionError("Maintenance requires root")
    if _MAINTENANCE.get():
        yield
        return
    descriptor = open_slot()
    try:
        with _open_drain(create=True):
            pass
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise CoordinatorBusy("Build host is active; drain retained; retry maintenance after work stops") from None
        with _open_drain() as drain:
            if os.fstat(drain).st_size:
                _recover_armed_lease(descriptor, drain)
        if os.fstat(descriptor).st_size:
            raise ValueError(
                "Interrupted build lease; drain retained. See the interrupted lease recovery procedure "
                "in docs/services/build-operations.md"
            )
        token = _MAINTENANCE.set(True)
        try:
            yield
        finally:
            _MAINTENANCE.reset(token)
        if release_drain:
            with _directory() as directory:
                os.unlink("drain", dir_fd=directory)
                os.fsync(directory)
    finally:
        os.close(descriptor)

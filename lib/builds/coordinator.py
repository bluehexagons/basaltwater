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
_COORDINATOR_MODULES = frozenset({"lib.builds.coordinator", "lib.build_coordinator"})
_LEGACY_JOB_MODULES = frozenset({"lib.builds.jobs", "lib.build_jobs"})
_LEGACY_WORKER_MODULES = frozenset({"lib.builds.worker", "lib.build_worker"})
_BUILD_HOST_SERVICE = "basaltwater-build-host.service"
_BUILD_HOST_UNIT = "etc/systemd/system/" + _BUILD_HOST_SERVICE
_BUILD_HOST_CONFIG = "etc/basaltwater/build-host/config.json"
_BUILD_HOST_ENTRYPOINT = "opt/basaltwater/common/service_tools/build_host.py"
_BUILD_HOST_EXEC_START = "ExecStart=/usr/bin/python3 -I /opt/basaltwater/common/service_tools/build_host.py --worker"
_RELOCATED_BUILD_SERVICES = (
    _BUILD_HOST_SERVICE,
    "basaltwater-build-webhook-admission.service",
    "basaltwater-build-webhooks.service",
)
_STOPPED_STATES = frozenset({"inactive", "failed"})
_LEGACY_GUIDE = "see docs/services/build-operations.md"


class CoordinatorBusy(RuntimeError):
    """Capacity is held or explicitly drained; queued work must remain queued."""


class BuildRecoveryRequired(ValueError):
    """The slot is unlocked but still holds a durable build lease."""


def _installed_worker_coordinator_module(root: Path) -> str | None:
    """Return the coordinator module imported by the installed worker, if coordinated."""
    try:
        tree = ast.parse((root / _BUILD_HOST_ENTRYPOINT).read_text(encoding="utf-8"))
        worker = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "run_worker")
        imported = next(
            (
                node.module
                for node in ast.walk(worker)
                if isinstance(node, ast.ImportFrom) and node.module in _COORDINATOR_MODULES
                and any(alias.name == "host_slot" and alias.asname is None for alias in node.names)
            ),
            None,
        )
        if imported is None:
            return None
        leased_execution = any(
            isinstance(node, ast.With)
            and any(isinstance(item.context_expr, ast.Call)
                    and isinstance(item.context_expr.func, ast.Name)
                    and item.context_expr.func.id == "host_slot" for item in node.items)
            and any(isinstance(call, ast.Call) and isinstance(call.func, ast.Name)
                    and call.func.id == "run_next" for call in ast.walk(node))
            for node in ast.walk(worker)
        )
        if leased_execution and os.path.lexists(root / LOCK.lstrip("/")):
            return imported
    except (OSError, UnicodeError, SyntaxError, StopIteration):
        pass
    return None


def _installed_worker_uses_job_store(root: Path) -> bool:
    """Verify the installed worker delegates job claims through BuildJobStore/run_next."""
    try:
        tree = ast.parse((root / _BUILD_HOST_ENTRYPOINT).read_text(encoding="utf-8"))
        worker = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "run_worker")
        imports_store = any(
            isinstance(node, ast.ImportFrom) and node.module in _LEGACY_JOB_MODULES
            and any(alias.name == "BuildJobStore" and alias.asname is None for alias in node.names)
            for node in ast.walk(worker)
        )
        imports_run = any(
            isinstance(node, ast.ImportFrom) and node.module in _LEGACY_WORKER_MODULES
            and any(alias.name == "run_next" and alias.asname is None for alias in node.names)
            for node in ast.walk(worker)
        )
        calls_run = any(
            isinstance(call, ast.Call) and isinstance(call.func, ast.Name) and call.func.id == "run_next"
            for call in ast.walk(worker)
        )
        return imports_store and imports_run and calls_run
    except (OSError, UnicodeError, SyntaxError, StopIteration):
        return False


def _service_systemd_state(
    service: str,
    *,
    detailed: bool = False,
    query_error: str,
    invalid_error: str,
) -> dict[str, str]:
    properties = (
        "LoadState,ActiveState,SubState,MainPID,FragmentPath,DropInPaths,NeedDaemonReload,KillMode"
        if detailed else "LoadState,ActiveState"
    )
    try:
        result = run(
            ["systemctl", "show", service, "--property=" + properties, "--no-pager"],
            check=False, capture_output=True, text=True, timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(query_error) from exc
    state = dict(line.split("=", 1) for line in (result.stdout or "").splitlines() if "=" in line)
    if (result.returncode != 0 or state.get("LoadState") not in {"loaded", "not-found"}
            or not state.get("ActiveState")):
        raise RuntimeError(invalid_error)
    return state


def _legacy_worker_state(*, detailed: bool = False) -> dict[str, str]:
    return _service_systemd_state(
        _BUILD_HOST_SERVICE,
        detailed=detailed,
        query_error="Cannot confirm legacy managed build-host worker is stopped; source unchanged",
        invalid_error=(
            "Finish builds and stop the legacy managed build-host worker before upgrading; "
            f"worker activity is active or uncertain; {_LEGACY_GUIDE}"
        ),
    )


def _legacy_state_root(root: Path) -> Path:
    """Read the verified legacy build-host state root without executing installed code."""
    from lib.builds.host_policy import MAX_POLICY_BYTES
    from lib.builds.inputs import _private_root
    from lib.builds.protocol import decode_document
    from lib.validation import validate_filesystem_path

    config_path = root / _BUILD_HOST_CONFIG
    maximum = MAX_POLICY_BYTES + 65536
    try:
        with _private_root(str(config_path.parent)) as parent_fd:
            descriptor = os.open(config_path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent_fd)
            try:
                before = os.fstat(descriptor)
                if (not stat.S_ISREG(before.st_mode) or before.st_uid != os.geteuid() or before.st_nlink != 1
                        or stat.S_IMODE(before.st_mode) != 0o600 or before.st_size > maximum):
                    raise ValueError("Legacy build-host configuration is unsafe")
                with os.fdopen(os.dup(descriptor), "rb") as stream:
                    raw = stream.read(maximum + 1)
                after = os.fstat(descriptor)
                identity = lambda info: (info.st_dev, info.st_ino, info.st_size,
                                         info.st_mtime_ns, info.st_ctime_ns)
                if len(raw) != before.st_size or identity(before) != identity(after):
                    raise ValueError("Legacy build-host configuration changed while reading")
            finally:
                os.close(descriptor)
        data = decode_document(raw, maximum=maximum)
        if not isinstance(data, dict) or not isinstance(data.get("roots"), dict):
            raise ValueError("Legacy build-host configuration lacks roots")
        state_path = data["roots"].get("state")
        if not isinstance(state_path, str):
            raise ValueError("Legacy build-host state root is missing")
        validate_filesystem_path(state_path, must_exist=False)
        if (not os.path.isabs(state_path) or os.path.normpath(state_path) != state_path or state_path == "/"
                or any(char.isspace() or char in "%:" for char in state_path)):
            raise ValueError("Legacy build-host state root is invalid")
        return Path(state_path) if root == Path("/") else root / state_path.lstrip("/")
    except (OSError, ValueError) as exc:
        raise RuntimeError(
            "Cannot verify the legacy managed build-host worker configuration for automatic upgrade; "
            f"finish builds and stop it manually; {_LEGACY_GUIDE}"
        ) from exc


def _verify_legacy_worker_unit(state: dict[str, str], unit: Path, root: Path) -> None:
    from lib.unit_transaction import snapshot_unit_file

    try:
        snapshot = snapshot_unit_file(str(unit))
    except (OSError, ValueError) as exc:
        raise RuntimeError(
            "Cannot verify the legacy managed build-host worker unit for automatic upgrade; "
            f"finish builds and stop it manually; {_LEGACY_GUIDE}"
        ) from exc
    if (snapshot is None or snapshot["uid"] != os.geteuid() or snapshot["mode"] & 0o022
            or _BUILD_HOST_EXEC_START not in snapshot["content"].splitlines()
            or state.get("LoadState") != "loaded"
            or state.get("FragmentPath") != str(unit)
            or state.get("NeedDaemonReload") != "no"
            or state.get("DropInPaths") != ""
            or state.get("KillMode") != "control-group"
            or not _installed_worker_uses_job_store(root)):
        raise RuntimeError(
            "Cannot verify the legacy managed build-host worker unit for automatic upgrade; "
            f"finish builds and stop it manually; {_LEGACY_GUIDE}"
        )


def _stop_idle_legacy_worker(root: Path) -> None:
    """Wait for active legacy jobs, verify no running claim, then stop the worker."""
    from lib.builds.inputs import _private_root
    from lib.builds.jobs import BuildJobStore

    if root == Path("/") and os.geteuid() != 0:
        raise PermissionError("Legacy build-host upgrade requires root")
    unit = root / _BUILD_HOST_UNIT
    state = _legacy_worker_state(detailed=True)
    if state["ActiveState"] in _STOPPED_STATES:
        return
    _verify_legacy_worker_unit(state, unit, root)
    state_dir = _legacy_state_root(root)
    try:
        store = BuildJobStore(str(state_dir / "jobs.json"))
    except (OSError, ValueError) as exc:
        raise RuntimeError(
            "Cannot open the legacy managed build-host state directory for automatic upgrade; "
            f"finish builds and stop it manually; {_LEGACY_GUIDE}"
        ) from exc

    deadline = time.monotonic() + WAIT_SECONDS
    waiting = False
    while True:
        if state["ActiveState"] == "active" and state.get("SubState") == "running":
            try:
                with _private_root(str(state_dir)) as parent_fd:
                    try:
                        worker_lock = os.open(
                            store.worker_lock_name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                            dir_fd=parent_fd,
                        )
                    except FileNotFoundError:
                        worker_lock = -1
                    if worker_lock >= 0:
                        try:
                            opened = os.fstat(worker_lock)
                            named = os.stat(store.worker_lock_name, dir_fd=parent_fd, follow_symlinks=False)
                            if (not stat.S_ISREG(opened.st_mode) or opened.st_uid != os.geteuid()
                                    or opened.st_nlink != 1 or stat.S_IMODE(opened.st_mode) != 0o600
                                    or (opened.st_dev, opened.st_ino) != (named.st_dev, named.st_ino)):
                                raise ValueError("Unsafe legacy build-host worker lock")
                            try:
                                fcntl.flock(worker_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                            except BlockingIOError:
                                pass
                            else:
                                try:
                                    current = os.stat(store.worker_lock_name, dir_fd=parent_fd, follow_symlinks=False)
                                    if (opened.st_dev, opened.st_ino) != (current.st_dev, current.st_ino):
                                        raise ValueError("Legacy build-host worker lock changed")
                                    try:
                                        ledger, _size = store.capacity_snapshot()
                                    except (FileNotFoundError, RuntimeError):
                                        ledger = None
                                    if ledger is not None:
                                        if any(job["state"] == "running" for job in ledger["jobs"].values()):
                                            raise RuntimeError(
                                                "Legacy managed build-host worker has a retained running build claim; "
                                                f"inspect the builder job ledger before upgrading; {_LEGACY_GUIDE}"
                                            )
                                        print("  Stopping idle legacy managed build-host worker", flush=True)
                                        run(["systemctl", "stop", _BUILD_HOST_SERVICE], timeout=120)
                                        after = _legacy_worker_state(detailed=True)
                                        if (after["ActiveState"] not in _STOPPED_STATES
                                                or after.get("MainPID") not in {"0", ""}):
                                            raise RuntimeError(
                                                "Could not confirm legacy managed build-host worker stopped; "
                                                f"source unchanged; {_LEGACY_GUIDE}"
                                            )
                                        return
                                finally:
                                    fcntl.flock(worker_lock, fcntl.LOCK_UN)
                        finally:
                            os.close(worker_lock)
            except (OSError, ValueError) as exc:
                raise RuntimeError(
                    "Cannot verify the legacy managed build-host worker state for automatic upgrade; "
                    f"finish builds and stop it manually; {_LEGACY_GUIDE}"
                ) from exc
        if time.monotonic() >= deadline:
            raise RuntimeError(
                f"Legacy managed build-host worker is still busy after {WAIT_SECONDS} seconds; "
                f"finish builds and retry setup; {_LEGACY_GUIDE}"
            )
        if not waiting:
            print(
                f"  Waiting up to {WAIT_SECONDS} seconds for legacy managed build-host builds to finish",
                flush=True,
            )
            waiting = True
        time.sleep(1)
        state = _legacy_worker_state(detailed=True)
        if state["ActiveState"] in _STOPPED_STATES:
            return
        _verify_legacy_worker_unit(state, unit, root)


def reject_active_legacy_worker(root: Path = Path("/"), *, stop_idle: bool = False) -> None:
    """Refuse source replacement while an uncoordinated worker can build.

    A coordinator installed by another producer does not upgrade the worker.
    Inspect installed code without importing it, and fail closed on uncertain
    systemd observations. When ``stop_idle`` is requested by builder setup,
    wait for active legacy jobs and stop a verified idle worker under its lock.
    """
    unit = root / _BUILD_HOST_UNIT
    enrollment = root / "etc/basaltwater/build-host"
    if not (os.path.lexists(unit) or os.path.lexists(enrollment)):
        return
    if _installed_worker_coordinator_module(root) is not None:
        return
    if stop_idle:
        _stop_idle_legacy_worker(root)
        return
    state = _legacy_worker_state(detailed=False)
    if state["ActiveState"] not in _STOPPED_STATES:
        raise RuntimeError(
            "Finish builds and stop the legacy managed build-host worker before upgrading; "
            f"worker activity is active or uncertain; {_LEGACY_GUIDE}"
        )


@contextmanager
def relocated_worker_upgrade(root: Path = Path("/")):
    """Restart idle pre-refactor build services across runtime replacement.

    Call only while ``maintenance(release_drain=False)`` already holds shared
    capacity and drain. Stopping active services that imported ``lib.build_*``
    before replacing ``/opt/basaltwater`` prevents later lazy imports from
    failing against the ``lib.builds.*`` package layout.
    """
    if _installed_worker_coordinator_module(root) != "lib.build_coordinator":
        yield
        return
    services = [name for name in _RELOCATED_BUILD_SERVICES if os.path.lexists(root / "etc/systemd/system" / name)]
    if not services:
        yield
        return
    active: list[str] = []
    for service in services:
        state = _service_systemd_state(
            service,
            detailed=True,
            query_error=f"Cannot confirm {service} state before runtime upgrade; source unchanged",
            invalid_error=f"Cannot confirm {service} state before runtime upgrade; source unchanged",
        )
        if state["ActiveState"] in _STOPPED_STATES:
            continue
        if state["ActiveState"] not in {"active", "activating"}:
            raise RuntimeError(
                f"Cannot stop {service} in state {state['ActiveState']} before runtime upgrade; source unchanged"
            )
        active.append(service)
    if not active:
        yield
        return
    print("  Stopping idle build services for runtime upgrade: " + ", ".join(active), flush=True)
    try:
        run(["systemctl", "stop", *active], timeout=120)
        for service in active:
            after = _service_systemd_state(
                service,
                detailed=True,
                query_error=f"Could not confirm {service} stopped before runtime upgrade; source unchanged",
                invalid_error=f"Could not confirm {service} stopped before runtime upgrade; source unchanged",
            )
            if after["ActiveState"] not in _STOPPED_STATES or after.get("MainPID") not in {"0", ""}:
                raise RuntimeError(f"Could not confirm {service} stopped before runtime upgrade; source unchanged")
        yield
    except BaseException:
        # A partial stop, or an activation that failed with the tree intact,
        # must not leave services inactive: a retry records only active ones.
        # Restored workers stay idle under the retained drain.
        if (root / _BUILD_HOST_ENTRYPOINT).is_file():
            try:
                run(["systemctl", "start", *active], check=False, timeout=120)
            except (OSError, subprocess.SubprocessError):
                pass
        raise
    # Drain remains active across the handoff into remote_setup; start the
    # upgraded services so even a non-builder setup leaves them on lib.builds.
    run(["systemctl", "start", *active], timeout=120)


def _directory():
    return directory_fd(DIRECTORY)


def _open_slot_in_dir(directory: int) -> int:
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


def _drained_in_dir(directory: int) -> bool:
    try:
        os.stat("drain", dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return True


def open_slot() -> int:
    """Open the existing immutable lock inode; never create it as a worker."""
    with _directory() as directory:
        return _open_slot_in_dir(directory)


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
    from lib.unit_transaction import replace_units, snapshot_unit_file

    unit_content = """[Unit]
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
"""
    unit_path = "/etc/systemd/system/" + RECOVERY_SERVICE
    if snapshot_unit_file(unit_path) == dict(
        content=unit_content, mode=0o644, uid=os.geteuid(), gid=os.getegid()
    ):
        state_result = run(
            [
                "systemctl", "show", RECOVERY_SERVICE,
                "--property=LoadState,ActiveState,UnitFileState,FragmentPath,NeedDaemonReload",
                "--no-pager",
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )
        props = dict(
            line.split("=", 1)
            for line in (getattr(state_result, "stdout", None) or "").splitlines()
            if "=" in line
        )
        if (
            state_result.returncode == 0
            and props.get("LoadState") == "loaded"
            and props.get("ActiveState") == "active"
            and props.get("UnitFileState") == "enabled"
            and props.get("FragmentPath") == unit_path
            and props.get("NeedDaemonReload") == "no"
        ):
            return
    replace_units({RECOVERY_SERVICE: unit_content}, activate=(RECOVERY_SERVICE,))


def drained() -> bool:
    """Any drain entry, including malformed state, refuses admission."""
    with _directory() as directory:
        return _drained_in_dir(directory)


@contextmanager
def host_slot(*, blocking: bool = False, mark_work: bool = True):
    """Acquire capacity; callers deferring the marker must set it before work."""
    deadline = time.monotonic() + (WAIT_SECONDS if blocking else 0)
    with _directory() as directory:
        descriptor = _open_slot_in_dir(directory)
        try:
            while True:
                if _drained_in_dir(directory):
                    raise CoordinatorBusy("Build host is drained")
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise CoordinatorBusy("Build host capacity unavailable") from None
                    time.sleep(0.2)
            if _drained_in_dir(directory):
                raise CoordinatorBusy("Build host is drained")
        except BaseException:
            os.close(descriptor)
            raise
    try:
        if os.fstat(descriptor).st_size:
            raise BuildRecoveryRequired("Build capacity requires administrator recovery")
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
            running = [job["request_id"] for job in ledger["jobs"].values() if job["state"] == "running"]
            if running:
                raise ValueError(f"Build {running[0]} still has a running claim; settle it with "
                                 f"--settle-interrupted-build {running[0]}; {_LEGACY_GUIDE}")
            with os.scandir(descriptor) as entries:
                if next(entries, None) is not None:
                    raise ValueError("Managed build scratch is not empty; inspect the interrupted build")
    except _KnownFailure:
        raise ValueError("The managed builder's protected roots could not be verified") from None


def settle_interrupted_build(request_id: str) -> dict:
    """Give up one build whose worker died, after proving that its work ended.

    The job becomes uncertain and is never replayed. Host capacity stays
    blocked, because lease recovery has its own checks and a confirmed reboot.
    """
    from common.service_tools.build_host import load_config
    from lib.builds.execution import require_stopped, unit_name
    from lib.builds.jobs import BuildJobStore
    from lib.builds.scratch import reclaim_scratch
    from lib.builds.worker import _KnownFailure

    if os.geteuid() != 0:
        raise PermissionError("Interrupted build recovery requires root")
    unit = unit_name(request_id)
    slot = open_slot()
    try:
        try:
            fcntl.flock(slot, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise CoordinatorBusy("Build host capacity is still held") from None
        # Builders from before shared capacity can hold a claim without a marker.
        if os.pread(slot, len(INTERRUPTED_LEASE) + 1, 0) not in {b"", INTERRUPTED_LEASE}:
            raise ValueError("Expected a recognized interrupted build lease")
        roots = load_config()["roots"]

        def cleanup(identifier: str, request: dict) -> bool:
            # The worker formats and mounts scratch itself, outside the build's own service.
            for service in (_BUILD_HOST_SERVICE, unit):
                require_stopped(service)
            reclaim_scratch(roots["scratch"], identifier, size_bytes=request["limits"]["scratch_bytes"],
                            work_stopped=True)
            return True

        with BuildJobStore(os.path.join(roots["state"], "jobs.json")).worker() as lease:
            return lease.recover_interrupted(request_id, cleanup=cleanup)
    except _KnownFailure:
        raise ValueError("The managed builder's protected roots could not be verified") from None
    finally:
        os.close(slot)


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

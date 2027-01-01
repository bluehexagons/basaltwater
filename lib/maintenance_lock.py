"""Serialize scheduled mutations with target setup on the same machine."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
import fcntl
import os
import stat
import time
from uuid import UUID

from lib.validation import validate_filesystem_path, validate_positive_integer


SETUP_LOCK_FILE = "/run/lock/basaltwater-setup.lock"
_BUILD_SLOT = ContextVar("basaltwater_maintenance_slot", default=None)
_REBOOT_PREFIX = b"basaltwater-reboot:"
_EXTERNAL_POWER_PREFIX = b"basaltwater-external-power:"


def _local_boot_id() -> str:
    with open("/proc/sys/kernel/random/boot_id", encoding="ascii") as handle:
        value = handle.read().strip()
    if str(UUID(value)) != value:
        raise ValueError("Invalid local boot ID")
    return value


def retain_reboot_drain(*, external: bool = False) -> None:
    """Persist reboot intent while maintenance owns idle build capacity."""
    if _BUILD_SLOT.get() is None:
        return  # This machine has no installed build coordinator.
    from lib.builds.coordinator import _directory

    boot_id = _local_boot_id()
    with _directory() as directory:
        descriptor = os.open("drain", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                             0o600, dir_fd=directory)
        try:
            prefix = _EXTERNAL_POWER_PREFIX if external else _REBOOT_PREFIX
            os.write(descriptor, prefix + boot_id.encode("ascii") + b"\n")
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        os.fsync(directory)


def recover_reboot_drain(*, cancel: bool = False) -> bool:
    """Recover only our reboot drain; never clear an interrupted build lease.

    Caller owns the setup lock. Cancellation must confirm shutdown -c before
    calling with cancel=True. Same-boot intent otherwise remains drained.
    """
    from lib.builds.coordinator import LOCK, _directory, open_slot

    if not os.path.lexists(LOCK):
        return False
    slot = open_slot()
    try:
        try:
            fcntl.flock(slot, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        if os.fstat(slot).st_size:
            return False
        with _directory() as directory:
            try:
                descriptor = os.open("drain", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                                     dir_fd=directory)
            except FileNotFoundError:
                return False
            try:
                info = os.fstat(descriptor)
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0
                        or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != 0o600):
                    raise ValueError("Unsafe reboot drain")
                content = os.read(descriptor, 128)
            finally:
                os.close(descriptor)
            prefix = next((value for value in (_REBOOT_PREFIX, _EXTERNAL_POWER_PREFIX)
                           if content.startswith(value)), None)
            if prefix is None:
                return False
            recorded = content[len(prefix):].decode("ascii").strip()
            if (str(UUID(recorded)) != recorded
                    or content != prefix + recorded.encode("ascii") + b"\n"
                    or info.st_size != len(content)):
                raise ValueError("Invalid reboot drain boot ID")
            # shutdown -c cannot cancel a provider's external power request.
            if cancel and prefix == _EXTERNAL_POWER_PREFIX:
                return False
            if not cancel and recorded == _local_boot_id():
                return False
            current = os.stat("drain", dir_fd=directory, follow_symlinks=False)
            if (current.st_dev, current.st_ino) != (info.st_dev, info.st_ino):
                raise ValueError("Reboot drain changed during recovery")
            os.unlink("drain", dir_fd=directory)
            os.fsync(directory)
            return True
    finally:
        os.close(slot)


def _wait_before_retry(deadline: float | None) -> bool:
    """Share one bounded wait across setup and idle builder polling."""
    if deadline is None:
        return False
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return False
    time.sleep(min(0.2, remaining))
    return time.monotonic() < deadline


def _acquire_setup_lock(descriptor: int, deadline: float | None) -> bool:
    while True:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            if not _wait_before_retry(deadline):
                return False


def _reserve_build_slot(stack: ExitStack, deadline: float | None) -> tuple[int | None, str]:
    """Retry an idle poll, but always defer to a build or retained drain."""
    from lib.builds.coordinator import LOCK, CoordinatorBusy, drained, host_slot

    while True:
        recover_reboot_drain()
        try:
            # Maintenance must not leave an interrupted build lease on failure.
            return stack.enter_context(host_slot(mark_work=False)), ""
        except CoordinatorBusy:
            if drained():
                return None, "build host drained"
            # An idle worker holds an empty slot while checking its queue.
            # Size only controls retries. Admission still requires the flock
            # and all the coordinator's checks, including interrupted leases.
            if os.stat(LOCK, follow_symlinks=False).st_size or not _wait_before_retry(deadline):
                return None, "build capacity in use"


@contextmanager
def maintenance_lock(
    *, build_slot: bool = True, wait_seconds: int = 0, on_busy: Callable[[str], None] | None = None,
) -> Iterator[bool]:
    """Acquire setup exclusion and optionally reserve idle build capacity."""
    if wait_seconds != 0:
        wait_seconds = validate_positive_integer(str(wait_seconds), "Setup lock wait")
    validate_filesystem_path(SETUP_LOCK_FILE, must_exist=False)
    descriptor = os.open(
        SETUP_LOCK_FILE,
        os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
        0o600,
    )
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
            raise ValueError("Unsafe target setup lock file")
        deadline = time.monotonic() + wait_seconds if wait_seconds else None
        if not _acquire_setup_lock(descriptor, deadline):
            if on_busy:
                on_busy("setup or maintenance running")
            yield False
        else:
            # Package updates and automatic restarts must also respect jobs
            # accepted outside setup, including Actions workers and webhooks.
            from lib.builds.coordinator import LOCK

            with ExitStack() as stack:
                token = None
                if build_slot and os.path.lexists(LOCK):
                    slot, reason = _reserve_build_slot(stack, deadline)
                    if slot is None:
                        if on_busy:
                            on_busy(reason)
                        yield False
                        return
                    token = _BUILD_SLOT.set(slot)
                try:
                    yield True
                finally:
                    if token is not None:
                        _BUILD_SLOT.reset(token)
    finally:
        os.close(descriptor)

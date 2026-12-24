"""Exact primary-group SSH admission owned by the build role installers."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import fcntl
import hashlib
import os
import re
import stat
from types import ModuleType
from typing import TYPE_CHECKING, Any

from lib.builds.target_maintenance import read_protected, trusted_path
from lib.concurrency import ROOT_LOCK_DIRECTORY
from lib.setup_directories import directory_fd
from lib.validators import validate_username

if TYPE_CHECKING:
    from lib.config import SetupConfig


SSH_ADMISSION_LOCK_DIR = ROOT_LOCK_DIRECTORY
SSH_ADMISSION_LOCK_NAME = ".basaltwater-ssh-admission.lock"


def build_host_recovery_groups(config: SetupConfig) -> list[str] | None:
    """Validate prior grants for a matching retry, never publish pending ones.

    Only the pre-admission portion of enrollment can defer generic hardening.
    The caller must verify and retain the existing effective SSH policy; the
    installer still owns reconciliation under its drain and worker lease.
    """
    from common import build_host_steps as host
    from lib.builds.protocol import encode_document

    if (getattr(config, "is_build_server", False) is not True
            or getattr(config, "disable_build_host", False) is not False
            or getattr(config, "build_host_enrollment", None) is None
            or config.machine_type not in {"vm", "hardware"}):
        return None
    raw = read_protected(host.MARKER_PATH, mode=0o600, maximum=host._MARKER_LIMIT)
    if raw is None:
        return None
    marker = host._parse_marker(raw)
    pending = marker["pending"]
    if pending is None:
        return None
    enrollment = host.parse_build_host_enrollment(config.build_host_enrollment)
    digest = hashlib.sha256(encode_document(enrollment, maximum=host.MAX_ENROLLMENT_BYTES)).hexdigest()
    if pending["enrollment_sha256"] != digest or pending["keys"] != enrollment["keys"]:
        raise RuntimeError("Build-host recovery requires the identical pending enrollment")
    if marker["ssh_pending"] is not None:
        raise RuntimeError("Incomplete build-host SSH admission transition requires reconciliation")
    # Reuse the same strict inventory and account checks as ordinary hardening.
    # Pending keys are deliberately absent from this completed-grant view.
    groups = _marker_transport_groups("build-host", host, marker, require_admission=True)
    groups.extend(managed_transport_groups(exclude_role="build-host"))
    return sorted(groups)


@contextmanager
def ssh_admission_lock(parent: str = SSH_ADMISSION_LOCK_DIR) -> Iterator[None]:
    """Serialize shared daemon policy edits; retain the protected lock inode."""
    if parent == SSH_ADMISSION_LOCK_DIR and not os.path.lexists(parent):
        os.makedirs(parent, mode=0o700, exist_ok=True)
    trusted_path(parent, directory=True)
    with directory_fd(parent) as parent_fd:
        descriptor = os.open(SSH_ADMISSION_LOCK_NAME,
                             os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                             0o600, dir_fd=parent_fd)
        try:
            info = os.fstat(descriptor)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_gid != 0
                    or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != 0o600):
                raise ValueError("Unsafe shared SSH admission lock")
            os.fsync(parent_fd)
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise RuntimeError("Managed SSH admission update is active; retry later") from exc
            yield
        finally:
            os.close(descriptor)


def cleanup_legacy_ssh_admission_lock(sshd_dropin_dir: str) -> None:
    """Remove the retired lock file under sshd_config.d once it is unused.

    Keeping a mutable lock file inside /etc/ssh/sshd_config.d triggers auditd's
    sshd_config watch on every acquisition. Remove only a verified, empty,
    root-owned lock file while no older process holds its advisory flock.
    """
    legacy_path = os.path.join(sshd_dropin_dir, SSH_ADMISSION_LOCK_NAME)
    if not os.path.lexists(legacy_path):
        return
    try:
        trusted_path(sshd_dropin_dir, directory=True)
        with directory_fd(sshd_dropin_dir) as parent_fd:
            descriptor = os.open(
                SSH_ADMISSION_LOCK_NAME,
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                dir_fd=parent_fd,
            )
            try:
                info = os.fstat(descriptor)
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_gid != 0
                        or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != 0o600
                        or info.st_size != 0):
                    return
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return
                os.unlink(SSH_ADMISSION_LOCK_NAME, dir_fd=parent_fd)
                os.fsync(parent_fd)
            finally:
                os.close(descriptor)
    except (OSError, ValueError):
        return


def admission_content(role: str, usernames: list[str]) -> bytes:
    """Encode literal transport groups; never accept OpenSSH pattern syntax."""
    prefixes = {"build-host": "bw-build-", "build-target": "bw-target-"}
    if role not in prefixes:
        raise ValueError("Unknown managed SSH role")
    for username in usernames:
        if (not validate_username(username)
                or re.fullmatch(prefixes[role] + r"[0-9a-f]{12}", username) is None):
            raise ValueError("Invalid managed SSH admission group")
    return ("".join(name + "\n" for name in sorted(set(usernames)))).encode("ascii")


def managed_transport_groups(*, exclude_role: str | None = None,
                             require_admission: bool = True) -> list[str]:
    """Read completed, marker-owned grants without migrating an installation.

    Installers exclude their own in-progress role while holding its existing
    maintenance ownership, and supply its freshly validated identities directly.
    Hardening only consumes admission already published by those installers.
    A refresh may leave another pre-migration role unadmitted, so the roles can
    be migrated sequentially without implicitly granting the other's access.
    """
    from common import build_host_steps as host, build_target_steps as target

    groups = []
    for role, owner in (("build-host", host), ("build-target", target)):
        if role == exclude_role:
            continue
        raw = read_protected(owner.MARKER_PATH, mode=0o600, maximum=owner._MARKER_LIMIT)
        if raw is None:
            continue
        marker = owner._parse_marker(raw)
        if role == "build-host" and marker["pending"] is not None:
            raise RuntimeError("Incomplete build-host SSH admission requires reconciliation")
        groups.extend(_marker_transport_groups(role, owner, marker, require_admission=require_admission))
    return sorted(groups)


def _marker_transport_groups(role: str, owner: ModuleType, marker: dict[str, Any], *,
                             require_admission: bool) -> list[str]:
    """Validate a parsed marker's completed inventory and exclusive identities."""
    from common import build_host_steps as host, build_target_steps as target

    if role == "build-host":
        users = [] if marker["disabled"] else [
            record["username"] for record in marker["principals"].values()
            if record["key"] is not None
        ]
        hashes = marker["files"].get("ssh", [])
    else:
        users = [] if marker["state"] == "disabled" else [
            target._username(principal) for principal in marker["principals"]
            if target._file_paths(principal)[1] in marker["files"]
        ]
        digest = marker["files"].get(owner.SSH_ADMISSION_PATH)
        hashes = [] if digest is None else [digest]
    content = read_protected(owner.SSH_ADMISSION_PATH, mode=0o600, maximum=owner._MARKER_LIMIT)
    if users and not hashes:
        if require_admission:
            raise RuntimeError(f"Rerun {role} enrollment under maintenance to establish SSH admission")
        if content is None:
            return []
    if ((content is None) != (not hashes)
            or content is not None and (
                hashlib.sha256(content).hexdigest() not in hashes
                or content != admission_content(role, users))):
        raise ValueError(f"Unowned, missing or modified {role} SSH admission")
    for principal, identity in marker["principals"].items():
        username = host._transport_username(principal) if role == "build-host" else target._username(principal)
        if username not in users:
            continue
        if role == "build-host":
            if not identity["managed"] or identity["uid"] is None or identity["gid"] is None:
                raise ValueError("Incomplete managed SSH transport identity")
            host._require_exclusive_transport_account(
                username, host.SSH_ROOT + "/" + username.removeprefix("bw-build-"),
                identity["uid"], identity["gid"],
            )
        else:
            target._identity(principal, identity)
    return users

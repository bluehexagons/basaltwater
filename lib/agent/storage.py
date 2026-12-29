"""Conservative retention helpers for managed coding-agent installations."""

from __future__ import annotations

import fcntl
import json
import os
import re
import stat
import time
from dataclasses import dataclass
from pathlib import Path

from lib.atomic_io import read_json_file, write_json_atomic
from lib.cleanup_paths import remove_checked_path
from lib.cleanup_process_observer import observed_executables
from lib.validation import validate_filesystem_path


_CODEX_RELEASE_COMPONENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]*")
_T3_ROTATED_LOG_PATTERN = re.compile(r".+\.(?:log|ndjson)\.[1-9][0-9]*$")
_MAX_CODEX_MANIFEST_BYTES = 64 * 1024
_LEGACY_CODEX_BACKUP = "codex.previous"


@dataclass(frozen=True)
class CodexRelease:
    """A standalone Codex release whose vendor layout was validated."""

    name: str
    path: str
    metadata: os.stat_result


@dataclass(frozen=True)
class CodexCleanupResult:
    """Outcome of one Codex release or backup reconciliation.

    ``errors`` always records incomplete work. ``deferred`` distinguishes an
    expected safety skip from a maintenance failure; it never proves inactivity.
    Readiness and update callers still inspect errors in either case.
    """

    found: tuple[str, ...] = ()
    retained: tuple[str, ...] = ()
    active: tuple[str, ...] = ()
    selected: tuple[str, ...] = ()
    removed: tuple[str, ...] = ()
    skipped: tuple[str, ...] = ()
    errors: tuple[str, ...] = ()
    deferred: bool = False


class _CodexProcessInventoryUnavailable(OSError):
    """Process visibility cannot establish that a cleanup candidate is idle."""


@dataclass(frozen=True)
class RotatedLog:
    """One regular numbered log rotation eligible for bounded cleanup."""

    path: str
    metadata: os.stat_result


@dataclass(frozen=True)
class T3LogCleanupResult:
    """Outcome of one T3 numbered-log reconciliation."""

    found_count: int = 0
    found_bytes: int = 0
    selected: tuple[str, ...] = ()
    selected_bytes: int = 0
    removed: tuple[str, ...] = ()
    removed_bytes: int = 0
    errors: tuple[str, ...] = ()


def _validate_user_directory_chain(home: str, path: str, uid: int) -> None:
    """Validate an existing, user-owned directory chain beneath ``home``."""
    validate_filesystem_path(home, must_exist=True)
    validate_filesystem_path(path, must_exist=True)
    absolute_home = os.path.abspath(home)
    absolute_path = os.path.abspath(path)
    if absolute_path == absolute_home:
        raise ValueError("managed path is the user home")
    if os.path.commonpath((absolute_home, absolute_path)) != absolute_home:
        raise ValueError("managed path is outside the user home")

    current = absolute_home
    relative_parts = os.path.relpath(absolute_path, absolute_home).split(os.path.sep)
    for part in ("", *relative_parts):
        if part:
            current = os.path.join(current, part)
        current_stat = os.lstat(current)
        if stat.S_ISLNK(current_stat.st_mode):
            raise ValueError(f"managed path contains a symbolic link: {current}")
        if not stat.S_ISDIR(current_stat.st_mode):
            raise ValueError(f"managed path component is not a directory: {current}")
        if current_stat.st_uid != uid:
            raise ValueError(f"managed path is not owned by uid {uid}: {current}")


def _validate_codex_release(entry: os.DirEntry[str], uid: int) -> CodexRelease:
    """Return a release only when its expected standalone layout is intact."""
    entry_stat = entry.stat(follow_symlinks=False)
    if not stat.S_ISDIR(entry_stat.st_mode) or entry.is_symlink():
        raise ValueError("release entry is not a regular directory")
    if entry_stat.st_uid != uid:
        raise ValueError(f"release entry is not owned by uid {uid}")

    manifest_path = os.path.join(entry.path, "codex-package.json")
    manifest_stat = os.lstat(manifest_path)
    if not stat.S_ISREG(manifest_stat.st_mode) or manifest_stat.st_uid != uid:
        raise ValueError("release manifest is not a user-owned regular file")
    if manifest_stat.st_size > _MAX_CODEX_MANIFEST_BYTES:
        raise ValueError("release manifest is unexpectedly large")
    with open(manifest_path, encoding="utf-8") as manifest_file:
        manifest = json.load(manifest_file)

    if not isinstance(manifest, dict):
        raise ValueError("release manifest is not an object")
    version = manifest.get("version")
    target = manifest.get("target")
    if (
        manifest.get("layoutVersion") != 1
        or manifest.get("variant") != "codex"
        or manifest.get("entrypoint") != "bin/codex"
        or not isinstance(version, str)
        or not _CODEX_RELEASE_COMPONENT.fullmatch(version)
        or not isinstance(target, str)
        or not _CODEX_RELEASE_COMPONENT.fullmatch(target)
        or entry.name != f"{version}-{target}"
    ):
        raise ValueError("release manifest does not match the supported Codex layout")

    executable_path = os.path.join(entry.path, "bin", "codex")
    _validate_user_directory_chain(entry.path, os.path.dirname(executable_path), uid)
    executable_stat = os.lstat(executable_path)
    if (
        not stat.S_ISREG(executable_stat.st_mode)
        or executable_stat.st_uid != uid
        or executable_stat.st_mode & 0o111 == 0
    ):
        raise ValueError("release entrypoint is not a user-owned executable")

    return CodexRelease(
        name=entry.name,
        path=entry.path,
        metadata=entry_stat,
    )


def _resolve_current_release(
    standalone_root: str,
    releases: dict[str, CodexRelease],
    uid: int,
) -> str:
    """Resolve the vendor-managed ``current`` link to a validated release."""
    current_path = os.path.join(standalone_root, "current")
    current_stat = os.lstat(current_path)
    if not stat.S_ISLNK(current_stat.st_mode) or current_stat.st_uid != uid:
        raise ValueError("Codex current entry is not a user-owned symbolic link")
    resolved = os.path.realpath(current_path)
    releases_root = os.path.realpath(os.path.join(standalone_root, "releases"))
    if os.path.dirname(resolved) != releases_root:
        raise ValueError("Codex current link does not target a direct release")
    current_name = os.path.basename(resolved)
    release = releases.get(current_name)
    if release is None or os.path.realpath(release.path) != resolved:
        raise ValueError("Codex current link does not target a validated release")
    return current_name


def codex_package_for_executable(home: str, executable: str) -> str | None:
    """Recognize a validated standalone package, including our rollback copy."""
    resolved = os.path.realpath(executable)
    package = os.path.dirname(os.path.dirname(resolved))
    if resolved != os.path.join(package, "bin", "codex"):
        return None
    releases = os.path.join(home, ".codex", "packages", "standalone", "releases")
    backups = os.path.join(home, ".local", "state", "basaltwater", "agent-backups")
    parent = os.path.dirname(package)
    if parent != releases and not (
        os.path.dirname(parent) == backups
        and os.path.basename(parent).startswith("codex-package-")
    ):
        return None
    try:
        uid = os.stat(home).st_uid
        _validate_user_directory_chain(home, package, uid)
        with os.scandir(parent) as entries:
            for entry in entries:
                if entry.path == package:
                    return _validate_codex_release(entry, uid).path
    except (OSError, ValueError):
        return None
    return None


def _selected_codex_release(
    home: str, releases: dict[str, CodexRelease], uid: int,
) -> str | None:
    """Protect a release selected by the account launcher independently of current."""
    launcher = os.path.join(home, ".local", "bin", "codex")
    try:
        info = os.lstat(launcher)
    except FileNotFoundError:
        return None
    _validate_user_directory_chain(home, os.path.dirname(launcher), uid)
    if info.st_uid != uid or not (stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode)):
        raise ValueError("unsafe selected Codex launcher")
    resolved = os.path.realpath(launcher, strict=True)
    target = os.stat(resolved)
    if not stat.S_ISREG(target.st_mode) or not target.st_mode & 0o111:
        raise ValueError("selected Codex executable cannot be verified")
    for name, release in releases.items():
        if os.path.commonpath((release.path, resolved)) == release.path:
            return name
    return None


def codex_update_supported(home: str, executable: str) -> bool:
    """Keep package-manager links and version-manager shims with their owner."""
    launcher = os.path.join(home, ".local", "bin", "codex")
    if os.path.abspath(executable) != launcher:
        return False
    if codex_package_for_executable(home, executable) is not None:
        return True
    # Legacy installations used a single file at the canonical user launcher.
    # Also accept the legacy rollback file produced by Basaltwater.
    return os.path.realpath(executable) in (
        launcher,
        os.path.join(home, ".local", "state", "basaltwater", "agent-backups", _LEGACY_CODEX_BACKUP),
    )


def _backup_entrypoint(release: CodexRelease) -> str:
    if release.name == _LEGACY_CODEX_BACKUP:
        return release.path
    return os.path.join(release.path, "bin", "codex")


def prune_codex_update_backups(home: str, keep: str, *, proc_root: str = "/proc") -> None:
    """Prune under the caller's update lock, preserving its new rollback copy."""
    result = _reconcile_codex_update_backups(
        home, os.stat(home).st_uid, keep, dry_run=False, proc_root=proc_root,
    )
    if result.errors:
        raise OSError("; ".join(result.errors))


def _reconcile_codex_update_backups(
    home: str, uid: int, keep: str, *, dry_run: bool, proc_root: str,
) -> CodexCleanupResult:
    """Reconcile recognized snapshots while the account update lock is held."""
    root = os.path.join(home, ".local", "state", "basaltwater", "agent-backups")
    _validate_user_directory_chain(home, root, uid)
    snapshots: dict[str, tuple[CodexRelease, os.stat_result]] = {}
    skipped: list[str] = []
    with os.scandir(root) as entries:
        for entry in entries:
            if not entry.name.startswith("codex-package-"):
                continue
            try:
                _validate_user_directory_chain(home, entry.path, uid)
                metadata = entry.stat(follow_symlinks=False)
                with os.scandir(entry.path) as contents:
                    children = list(contents)
                if len(children) != 1:
                    raise ValueError("snapshot does not contain exactly one package")
                release = _validate_codex_release(children[0], uid)
            except (OSError, ValueError):
                skipped.append(entry.name)
                continue
            snapshots[entry.name] = (release, metadata)

    # Updates before package snapshots kept one copied executable. Once the
    # recorded rollback is a package snapshot, that file is only a candidate.
    legacy_path = os.path.join(root, _LEGACY_CODEX_BACKUP)
    if os.path.abspath(keep) != legacy_path:
        try:
            legacy = os.lstat(legacy_path)
        except FileNotFoundError:
            legacy = None
        if legacy is not None:
            if stat.S_ISREG(legacy.st_mode) and legacy.st_uid == uid and legacy.st_mode & 0o111:
                snapshots[_LEGACY_CODEX_BACKUP] = (
                    CodexRelease(_LEGACY_CODEX_BACKUP, legacy_path, legacy), legacy,
                )
            else:
                skipped.append(_LEGACY_CODEX_BACKUP)

    releases = {name: release for name, (release, _info) in snapshots.items()}
    found = tuple(sorted(releases))
    if not found:
        return CodexCleanupResult(skipped=tuple(sorted(skipped)))
    retained = {
        name for name, release in releases.items()
        if release.path == os.path.dirname(os.path.dirname(os.path.realpath(keep)))
    }
    if not set(releases) - retained:
        # A verified rollback alone needs no inactivity proof: nothing can be
        # deleted, even when unrelated process executables are inaccessible.
        return CodexCleanupResult(
            found=found, retained=tuple(sorted(retained)), skipped=tuple(sorted(skipped)),
        )
    removed: list[str] = []
    selected: list[str] = []
    active: set[str] = set()
    errors: list[str] = []
    deferred = False

    def protected() -> set[str]:
        launcher = os.path.join(home, ".local", "bin", "codex")
        info = os.stat(launcher)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != uid or not info.st_mode & 0o111:
            raise ValueError("selected Codex executable cannot be verified")
        executables = {
            os.path.realpath(launcher),
            os.path.realpath(os.path.join(home, ".codex", "packages", "standalone", "current", "bin", "codex")),
        }
        active.update(_active_codex_releases(releases, uid, proc_root))
        return active | {
            name for name, release in releases.items()
            if _backup_entrypoint(release) in executables
        }

    try:
        retained.update(protected())
        for name in sorted(set(releases) - retained):
            path = os.path.join(root, name)

            def in_use() -> bool:
                retained.update(protected())
                return name in retained

            if remove_checked_path(
                path, snapshots[name][1], uid=uid, dry_run=dry_run, in_use=in_use,
            ):
                selected.append(name)
                if not dry_run:
                    removed.append(name)
    except (OSError, ValueError) as exc:
        # Partial or unverifiable process inventories never establish inactivity.
        recovery = getattr(exc, "recovery_path", None)
        details = f"{exc}; recovery path: {recovery}" if recovery else str(exc)
        errors.append(f"Codex backup cleanup deferred: {details}")
        deferred = isinstance(exc, _CodexProcessInventoryUnavailable)
        retained.update(set(releases) - set(removed))
    return CodexCleanupResult(
        found=found, retained=tuple(sorted(retained)), active=tuple(sorted(active)),
        selected=tuple(selected), removed=tuple(removed), skipped=tuple(sorted(skipped)),
        errors=tuple(errors), deferred=deferred,
    )


def _replace_duplicate(home: str, state_path: str, state: dict, record: dict, *, dry_run: bool) -> str:
    """Pin the vendor rollback independently before dropping the duplicate."""
    from lib.agent.codex_integrity import duplicate, package_digest, previous_release, snapshot

    keep = record["backup_path"]
    digest = record.get("backup_sha256")
    if digest is not None and package_digest(Path(keep).parents[1]) != digest:
        raise ValueError("Recorded Codex backup integrity check failed")
    if record["status"] != "current":
        return keep
    try:
        if not duplicate(home, keep):
            return keep
        previous = previous_release(home)
    except (OSError, ValueError, RuntimeError, IndexError):
        return keep
    root = Path(keep).parents[3]
    if previous.stat().st_dev != root.stat().st_dev:
        return keep
    if dry_run:
        # Model the changed pointer without creating links or executing code.
        return str(previous / "bin/codex")
    from lib.agent.cli import _tool_smoke_test, _tool_version

    executable = str(previous / "bin/codex")
    if (_tool_version("codex", executable) != "codex-cli " + previous.name.split("-")[0]
            or not _tool_smoke_test(executable) or previous_release(home) != previous):
        return keep
    # The vendor can unlink its previous release on the next background update.
    # A separate directory of links survives that pruning and shares no files
    # with the active version. A different device cannot provide this guarantee.
    replacement, digest = snapshot(previous, root, link=True)
    if not duplicate(home, keep):
        raise ValueError("Codex selection changed during backup verification")
    record.update(backup_path=replacement, backup_sha256=digest)
    write_json_atomic(state_path, state, sort_keys=True)
    return replacement


def cleanup_codex_update_backups(
    home: str, uid: int, *, dry_run: bool, proc_root: str = "/proc",
) -> CodexCleanupResult:
    """Retire deferred snapshots using completed update state and its real lock.

    Open only the existing lock: the updater creates and never replaces it.
    Linux flock on a read-only descriptor shares the updater's exclusive lock
    without creating files, including during dry runs. Missing evidence defers.
    """
    directory = os.path.join(home, ".local", "state", "basaltwater")
    root = os.path.join(directory, "agent-backups")
    if not os.path.lexists(root):
        return CodexCleanupResult()
    descriptor = -1
    try:
        _validate_user_directory_chain(home, root, uid)
        with os.scandir(root) as entries:
            if not any(entry.name.startswith("codex-package-") for entry in entries):
                return CodexCleanupResult()
        lock_path = os.path.join(directory, "agent-update.lock")
        descriptor = os.open(lock_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        lock_info = os.fstat(descriptor)
        if not stat.S_ISREG(lock_info.st_mode) or lock_info.st_uid != uid:
            raise ValueError("unsafe agent update lock")
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        linked_info = os.lstat(lock_path)
        if (linked_info.st_dev, linked_info.st_ino) != (lock_info.st_dev, lock_info.st_ino):
            raise ValueError("agent update lock changed")
        state_path = os.path.join(directory, "agent-tools.json")
        info = os.lstat(state_path)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != uid:
            raise ValueError("unsafe agent update state")
        state = read_json_file(state_path)
        if (
            not isinstance(state, dict) or type(state.get("schema_version")) is not int
            or state["schema_version"] != 1 or not isinstance(state.get("tools"), dict)
        ):
            raise ValueError("unsupported agent update state")
        record = state["tools"].get("codex")
        if (
            not isinstance(record, dict) or record.get("tool") != "codex"
            or record.get("status") not in ("updated", "current", "failed")
            or record.get("path") != os.path.join(home, ".local", "bin", "codex")
            or not isinstance(record.get("backup_path"), str)
        ):
            raise ValueError("missing or incomplete Codex update record")
        keep = record["backup_path"]
        validate_filesystem_path(keep, must_exist=True)
        package = codex_package_for_executable(home, keep)
        if package is not None:
            if (
                keep != os.path.join(package, "bin", "codex")
                or os.path.dirname(os.path.dirname(package)) != root
            ):
                raise ValueError("unrecognized Codex rollback path")
            keep = _replace_duplicate(home, state_path, state, record, dry_run=dry_run)
        elif keep == os.path.join(root, _LEGACY_CODEX_BACKUP):
            _validate_user_directory_chain(home, root, uid)
            info = os.lstat(keep)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != uid or not info.st_mode & 0o111:
                raise ValueError("unsafe legacy Codex rollback")
        else:
            raise ValueError("unverifiable Codex rollback package")
        return _reconcile_codex_update_backups(
            home, uid, keep, dry_run=dry_run, proc_root=proc_root,
        )
    except BlockingIOError:
        return CodexCleanupResult(
            errors=("Codex backup cleanup deferred: agent update lock is busy",),
            deferred=True,
        )
    except (OSError, ValueError, RuntimeError, IndexError) as exc:
        return CodexCleanupResult(errors=(f"Codex backup cleanup deferred: {exc}",))
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def _active_codex_releases(
    releases: dict[str, CodexRelease],
    uid: int,
    proc_root: str,
) -> set[str]:
    """Find running releases, refusing incomplete account process inventories."""
    active: set[str] = set()
    if proc_root == "/proc":
        try:
            observed = observed_executables(uid)
        except OSError as exc:
            raise _CodexProcessInventoryUnavailable(str(exc)) from exc
        if observed is not None:
            return {
                name for name, release in releases.items()
                if any(os.path.commonpath((release.path, executable)) == release.path for executable in observed)
            }
    try:
        with os.scandir(proc_root) as processes:
            for process in processes:
                if not process.name.isdigit():
                    continue
                try:
                    if process.stat(follow_symlinks=False).st_uid != uid:
                        continue
                    executable = os.path.realpath(os.readlink(os.path.join(process.path, "exe")))
                except (FileNotFoundError, ProcessLookupError):
                    if os.path.exists(process.path):
                        raise _CodexProcessInventoryUnavailable(
                            f"cannot verify executable for remaining user process {process.name}"
                        ) from None
                    continue
                except OSError as exc:
                    raise _CodexProcessInventoryUnavailable(
                        f"cannot inventory user process executable (pid {process.name}: "
                        f"{exc.strerror or type(exc).__name__})"
                    ) from None
                for name, release in releases.items():
                    try:
                        inside_release = (
                            os.path.commonpath((release.path, executable)) == release.path
                        )
                    except ValueError:
                        inside_release = False
                    if inside_release:
                        active.add(name)
                        break
    except _CodexProcessInventoryUnavailable:
        raise
    except OSError as exc:
        raise _CodexProcessInventoryUnavailable("cannot inventory user processes") from exc
    return active


def cleanup_codex_standalone_releases(
    home: str,
    uid: int,
    *,
    dry_run: bool,
    keep_rollback: int = 1,
    proc_root: str = "/proc",
) -> CodexCleanupResult:
    """Keep current, rollback, and active Codex releases; prune validated extras."""
    if keep_rollback < 0:
        raise ValueError("keep_rollback must not be negative")
    standalone_root = os.path.join(home, ".codex", "packages", "standalone")
    releases_root = os.path.join(standalone_root, "releases")
    if not os.path.lexists(standalone_root):
        return CodexCleanupResult()

    errors: list[str] = []
    skipped: list[str] = []
    releases: dict[str, CodexRelease] = {}
    try:
        _validate_user_directory_chain(home, releases_root, uid)
        with os.scandir(releases_root) as entries:
            for entry in entries:
                try:
                    release = _validate_codex_release(entry, uid)
                except (OSError, ValueError, json.JSONDecodeError):
                    skipped.append(entry.name)
                    continue
                releases[release.name] = release
    except (OSError, ValueError) as exc:
        return CodexCleanupResult(errors=(f"Codex release inventory: {exc}",))

    found = tuple(sorted(releases))
    try:
        current = _resolve_current_release(standalone_root, releases, uid)
        current_link_stat = os.lstat(os.path.join(standalone_root, "current"))
    except (OSError, ValueError) as exc:
        return CodexCleanupResult(
            found=found,
            retained=found,
            skipped=tuple(sorted(skipped)),
            errors=(f"Codex current release: {exc}",),
        )
    # Current plus the configured rollback allowance already protects every
    # release. Avoid requiring process access when deletion is impossible.
    if len(releases) <= 1 + keep_rollback:
        return CodexCleanupResult(found=found, retained=found, skipped=tuple(sorted(skipped)))
    retained = {current}
    from lib.agent.codex_integrity import previous_selection

    try:
        retained.add(previous_selection(home).name)
        keep_rollback = max(0, keep_rollback - 1)
    except (OSError, ValueError, RuntimeError):
        pass  # Older installers lack history. Keep the ordinary allowance.
    try:
        launcher_release = _selected_codex_release(home, releases, uid)
        if launcher_release is not None:
            retained.add(launcher_release)
    except (OSError, ValueError) as exc:
        return CodexCleanupResult(
            found=found, retained=found, skipped=tuple(sorted(skipped)),
            errors=(f"Codex launcher selection: {exc}",),
        )
    if len(set(releases) - retained) <= keep_rollback:
        return CodexCleanupResult(found=found, retained=found, skipped=tuple(sorted(skipped)))
    try:
        active = _active_codex_releases(releases, uid, proc_root)
    except OSError as exc:
        return CodexCleanupResult(
            found=found,
            retained=found,
            skipped=tuple(sorted(skipped)),
            errors=(f"Codex process inventory: {exc}",),
            deferred=isinstance(exc, _CodexProcessInventoryUnavailable),
        )

    retained.update(active)
    rollback_candidates = sorted(
        (release for release in releases.values() if release.name not in retained),
        key=lambda release: (release.metadata.st_mtime, release.name),
        reverse=True,
    )
    retained.update(release.name for release in rollback_candidates[:keep_rollback])
    selected = tuple(sorted(set(releases) - retained))
    if dry_run or not selected:
        return CodexCleanupResult(
            found=found,
            retained=tuple(sorted(retained)),
            active=tuple(sorted(active)),
            selected=selected,
            skipped=tuple(sorted(skipped)),
            errors=tuple(errors),
        )

    removed: list[str] = []
    deferred = False
    for name in selected:
        release = releases[name]
        try:
            def in_use() -> bool:
                latest_link_stat = os.lstat(os.path.join(standalone_root, "current"))
                if (
                    latest_link_stat.st_dev != current_link_stat.st_dev
                    or latest_link_stat.st_ino != current_link_stat.st_ino
                ):
                    raise OSError("Codex current release changed during cleanup")
                if name in (
                    _resolve_current_release(standalone_root, releases, uid),
                    _selected_codex_release(home, releases, uid),
                ):
                    retained.add(name)
                    return True
                if name in _active_codex_releases({name: release}, uid, proc_root):
                    retained.add(name)
                    active.add(name)
                    return True
                return False

            if remove_checked_path(release.path, release.metadata, uid=uid, in_use=in_use):
                removed.append(name)
        except (OSError, ValueError) as exc:
            recovery = getattr(exc, "recovery_path", None)
            details = f"{exc}; recovery path: {recovery}" if recovery else str(exc)
            errors.append(f"{release.path}: {details}")
            deferred = isinstance(exc, _CodexProcessInventoryUnavailable)
            retained.update(set(releases) - set(removed))
            break

    return CodexCleanupResult(
        found=found,
        retained=tuple(sorted(retained)),
        active=tuple(sorted(active)),
        selected=selected,
        removed=tuple(sorted(removed)),
        skipped=tuple(sorted(skipped)),
        errors=tuple(errors),
        deferred=deferred,
    )


def _inventory_t3_rotated_logs(home: str, uid: int, base_dir: str | None) -> list[RotatedLog]:
    """Inventory only user-owned, regular numbered rotations without links."""
    log_root = os.path.join(base_dir or os.path.join(home, ".t3"), "userdata", "logs")
    if not os.path.lexists(log_root):
        return []
    _validate_user_directory_chain(home, log_root, uid)

    logs: list[RotatedLog] = []
    for current_root, directories, filenames in os.walk(
        log_root,
        topdown=True,
        followlinks=False,
    ):
        directories[:] = [
            name
            for name in directories
            if not name.startswith(".basaltwater-dispose-")
            and not os.path.islink(os.path.join(current_root, name))
        ]
        for filename in filenames:
            if not _T3_ROTATED_LOG_PATTERN.fullmatch(filename):
                continue
            path = os.path.join(current_root, filename)
            path_stat = os.lstat(path)
            if not stat.S_ISREG(path_stat.st_mode) or path_stat.st_uid != uid:
                continue
            logs.append(RotatedLog(path=path, metadata=path_stat))
    return logs


def cleanup_t3_rotated_logs(
    home: str,
    uid: int,
    *,
    dry_run: bool,
    max_bytes: int,
    max_age_days: int,
    base_dir: str | None = None,
) -> T3LogCleanupResult:
    """Prune only numbered T3 rotations by age and total retained size."""
    try:
        logs = _inventory_t3_rotated_logs(home, uid, base_dir)
    except (OSError, ValueError) as exc:
        return T3LogCleanupResult(errors=(f"T3 rotated log inventory: {exc}",))
    if not logs:
        return T3LogCleanupResult()

    cutoff = time.time() - (max_age_days * 24 * 60 * 60)
    selected_paths = {entry.path for entry in logs if entry.metadata.st_mtime < cutoff}
    retained_bytes = sum(
        entry.metadata.st_size for entry in logs if entry.path not in selected_paths
    )
    if retained_bytes > max_bytes:
        for entry in sorted(logs, key=lambda candidate: candidate.metadata.st_mtime):
            if entry.path in selected_paths:
                continue
            selected_paths.add(entry.path)
            retained_bytes -= entry.metadata.st_size
            if retained_bytes <= max_bytes:
                break

    selected = tuple(entry.path for entry in logs if entry.path in selected_paths)
    selected_bytes = sum(
        entry.metadata.st_size for entry in logs if entry.path in selected_paths
    )
    if dry_run:
        return T3LogCleanupResult(
            found_count=len(logs),
            found_bytes=sum(entry.metadata.st_size for entry in logs),
            selected=selected,
            selected_bytes=selected_bytes,
        )

    removed: list[str] = []
    removed_bytes = 0
    errors: list[str] = []
    for entry in logs:
        if entry.path not in selected_paths:
            continue
        try:
            if remove_checked_path(entry.path, entry.metadata, uid=uid, in_use=lambda: False):
                removed.append(entry.path)
                removed_bytes += entry.metadata.st_size
        except (OSError, ValueError) as exc:
            recovery = getattr(exc, "recovery_path", None)
            details = f"{exc}; recovery path: {recovery}" if recovery else str(exc)
            errors.append(f"{entry.path}: {details}")

    return T3LogCleanupResult(
        found_count=len(logs),
        found_bytes=sum(entry.metadata.st_size for entry in logs),
        selected=selected,
        selected_bytes=selected_bytes,
        removed=tuple(removed),
        removed_bytes=removed_bytes,
        errors=tuple(errors),
    )

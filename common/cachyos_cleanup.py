"""Conservative cleanup for the native CachyOS package cache."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
import os
from pathlib import Path
import pwd
import re
import stat
import subprocess
import sys
import time
from typing import TYPE_CHECKING

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from lib.maintenance_defaults import CLEANUP_COMMAND_TIMEOUT_SECONDS
from lib.package_update_errors import strip_pacman_sync_db_stderr
from lib.remote_utils import is_dry_run, run
from lib.streamed_process import run_captured
from lib.validation import validate_arch_package_name, validate_filesystem_path

if TYPE_CHECKING:
    from lib.config import SetupConfig


PACKAGE_CACHE = Path("/var/cache/pacman/pkg")
PACMAN_LOCK = Path("/var/lib/pacman/db.lck")
PACSORT = "/usr/bin/pacsort"
KEEP_VERSIONS = 2
MIN_AGE_DAYS = 14
_ROLLBACK_PACKAGE = re.compile(
    r"^(?:lib32-)?(?:linux|dkms|mesa|vulkan|nvidia|amdvlk|intel-media|libva|libglvnd|libdrm|xf86-video|"
    r"amd-ucode|intel-ucode|grub|systemd|dracut|mkinitcpio|limine|efibootmgr|refind|shim|"
    r"cachyos-kernel|cachyos-plymouth)(?:-|$)"
)
PRESSURE_KEEP_VERSIONS = 1
PRESSURE_MIN_AGE_DAYS = 7
PRESSURE_TARGET_BYTES = 2 * 1024**3
PRESSURE_MIN_INODES = 10000
_INVENTORY_LIMIT = 1024 * 1024
_ARCHIVE = re.compile(r"([A-Za-z0-9@_+.:-]+)\.pkg\.tar(?:\.(?:zst|xz|gz|bz2|lrz|lzo|lz4|lz|Z))?")
_ARCHIVE_VERSION = re.compile(r"(?:[0-9]+:)?[A-Za-z0-9@_+.]+")
_ENVIRONMENT = {"LC_ALL": "C", "PATH": "/usr/bin:/bin"}
# Pacman downloads into a private directory owned by DownloadUser, then moves
# finished files into the cache. An interrupted transaction leaves it behind.
_DOWNLOAD_DIRECTORY = re.compile(r"download-[A-Za-z0-9]{6}")
_MIRRORLIST_BACKUP = re.compile(r"/etc/pacman\.d/[A-Za-z0-9_-]*mirrorlist\.pacnew")
PACMAN_CONF_BACKUP = "/etc/pacman.conf.pacnew"


@dataclass(frozen=True)
class Archive:
    path: Path
    info: os.stat_result


@dataclass(frozen=True)
class PackageArchive(Archive):
    package: str
    version: str
    architecture: str


def _cache_available() -> bool:
    """Never follow a redirected or user-writable system cache directory."""
    validate_filesystem_path(str(PACKAGE_CACHE))
    for path in reversed((PACKAGE_CACHE, *PACKAGE_CACHE.parents)):
        if path.is_symlink():
            raise RuntimeError("Pacman cache cleanup refuses symlinked cache paths; manage that cache manually")
        if not path.exists():
            return False
        metadata = path.stat()
        if not stat.S_ISDIR(metadata.st_mode) or metadata.st_uid != 0 or metadata.st_mode & 0o022:
            raise RuntimeError("Pacman cache cleanup requires a root-owned directory without group/other write access")
    return True


def _last_used(info: os.stat_result) -> float:
    """Date an archive by its arrival here, not by its age on the mirror.

    Pacman sets both atime and mtime to the server's Last-Modified time, and
    noatime mounts (CachyOS's default) never advance atime afterwards. Only
    ctime records when the finished download was moved into this cache.
    """
    return max(info.st_atime, info.st_mtime, info.st_ctime)


def _package_transaction_active() -> bool:
    return PACMAN_LOCK.exists() or PACMAN_LOCK.is_symlink()


def _under_pressure() -> bool:
    capacity = os.statvfs(PACKAGE_CACHE)
    return (capacity.f_bavail * capacity.f_frsize < PRESSURE_TARGET_BYTES
            or (capacity.f_files > 0 and capacity.f_favail < PRESSURE_MIN_INODES))


def _surplus_archives(keep: int, *, compact: bool = False) -> list[PackageArchive]:
    # Feed only completed files to the native version sorter. paccache's
    # filename glob includes .part files and counts duplicate formats as versions.
    archives: dict[str, PackageArchive] = {}
    inventory_size = 0
    for path in PACKAGE_CACHE.iterdir():
        match = _ARCHIVE.fullmatch(path.name)
        if match is None:
            continue
        parts = match[1].rsplit("-", 3)
        if len(parts) != 4 or not all(parts):
            continue
        package, version, release, architecture = parts
        if not _ARCHIVE_VERSION.fullmatch(version) or any(":" in field for field in (package, release, architecture)):
            continue
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_nlink != 1:
            continue
        archives[path.name] = PackageArchive(path, info, package, f"{version}-{release}", architecture)
        inventory_size += len(path.name) + 1  # The archive pattern permits only ASCII.
        if inventory_size > _INVENTORY_LIMIT:
            raise RuntimeError("Pacman cache inventory exceeded its limits; no archives were removed")
    if not archives:
        return []
    try:
        ordered = run_captured([PACSORT, "--files", "--reverse", "--null"], env=_ENVIRONMENT,
                               input_data=("\0".join(archives) + "\0").encode("ascii"),
                               max_bytes=_INVENTORY_LIMIT, timeout=CLEANUP_COMMAND_TIMEOUT_SECONDS)
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError("Pacman cache inventory failed or exceeded its limits; no archives were removed") from exc
    if ordered.returncode or (ordered.stderr or "").strip():
        raise RuntimeError("Pacman cache inventory failed; inspect pacsort locally and rerun setup")
    output = ordered.stdout or ""
    names = output.removesuffix("\0").split("\0")
    if not output.endswith("\0") or len(names) != len(archives) or set(names) != archives.keys():
        raise RuntimeError("Unrecognized pacsort inventory; no package archives were removed")
    retained: dict[tuple[str, str], set[str]] = {}
    surplus = []
    for name in names:
        archive = archives[name]
        versions = retained.setdefault((archive.package, archive.architecture), set())
        limit = 1 if compact and not _ROLLBACK_PACKAGE.match(archive.package) else keep
        if len(versions) < limit:
            versions.add(archive.version)
        elif archive.version not in versions:
            surplus.append(archive)
    return surplus


def _eligible_archives(surplus: list[PackageArchive], cutoff: float) -> dict[Path, Archive]:
    """Select idle surplus archives and signatures, keeping installed versions."""
    if not surplus:
        return {}
    try:
        query = run_captured(["/usr/bin/pacman", "-Q"], env=_ENVIRONMENT, timeout=30, max_bytes=_INVENTORY_LIMIT)
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError("Installed package inventory failed or exceeded its limits; no archives were removed") from exc
    if query.returncode or strip_pacman_sync_db_stderr(query.stderr or "") or not (query.stdout or "").strip():
        raise RuntimeError("Cannot inspect installed package versions; no archives were removed")
    installed = {}
    for line in (query.stdout or "").splitlines():
        fields = line.split()
        if len(fields) != 2 or fields[0] in installed:
            raise RuntimeError("Unrecognized pacman package inventory; no archives were removed")
        installed[validate_arch_package_name(fields[0])] = fields[1]
    eligible: dict[Path, Archive] = {}
    for archive in surplus:
        version = installed.get(archive.package, "")
        if (version.removeprefix("0:") == archive.version.removeprefix("0:")
                or (":" not in archive.version and version.split(":", 1)[-1] == archive.version)):
            continue  # Retain the installed version even after a downgrade.
        if _last_used(archive.info) >= cutoff:
            continue
        eligible[archive.path] = archive
        signature = archive.path.with_suffix(archive.path.suffix + ".sig")
        try:
            info = signature.lstat()
        except FileNotFoundError:
            continue
        if (stat.S_ISREG(info.st_mode) and info.st_uid == 0 and info.st_nlink == 1
                and _last_used(info) < cutoff):
            eligible[signature] = Archive(signature, info)
    return eligible


def _download_owners() -> set[int]:
    owners = {0}
    try:
        owners.add(pwd.getpwnam("alpm").pw_uid)
    except KeyError:
        pass
    return owners


def _interrupted_downloads(cutoff: float) -> list[Archive]:
    """Find private download directories left by an interrupted transaction."""
    owners = _download_owners()
    stale = []
    for path in PACKAGE_CACHE.iterdir():
        if not _DOWNLOAD_DIRECTORY.fullmatch(path.name):
            continue
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISDIR(info.st_mode) and info.st_uid in owners and _last_used(info) < cutoff:
            stale.append(Archive(path, info))
    return stale


def _remove_interrupted_download(directory: Archive, cutoff: float) -> int | None:
    """Remove one flat, idle download directory. Return its size, or None if kept."""
    try:
        descriptor = os.open(directory.path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        return None
    try:
        info = os.fstat(descriptor)
        if (info.st_dev, info.st_ino) != (directory.info.st_dev, directory.info.st_ino):
            return None
        names = os.listdir(descriptor)
        size = 0
        for name in names:
            entry = os.stat(name, dir_fd=descriptor, follow_symlinks=False)
            # A download directory holds only partial and finished files.
            if not stat.S_ISREG(entry.st_mode) or entry.st_nlink != 1 or _last_used(entry) >= cutoff:
                return None
            size += entry.st_size
        for name in names:
            os.unlink(name, dir_fd=descriptor)
        directory.path.rmdir()
        return size
    except OSError:
        return None  # Changed during inspection; a later run can retry.
    finally:
        os.close(descriptor)


def prune_package_cache(
    *, dry_run: bool, pressure: bool = False, compact: bool = False, summary: dict[str, object] | None = None,
) -> int:
    """Prune old top-level archives after retaining complete cached versions."""
    if not dry_run and os.geteuid() != 0:
        raise RuntimeError("Package-cache removal must run as root through the setup step")
    if compact and pressure:
        raise ValueError("Choose one package cache policy")
    def report(text: str) -> None:
        if summary is None:
            print(text)

    def capacity() -> tuple[int | None, bool | None]:
        try:
            stats = os.statvfs(PACKAGE_CACHE)
        except OSError:
            return None, None
        free = max(0, stats.f_bavail * stats.f_frsize)
        low = free < PRESSURE_TARGET_BYTES or (stats.f_files > 0 and stats.f_favail < PRESSURE_MIN_INODES)
        return free, low

    if not _cache_available():
        report("  Pacman package cache absent; nothing to prune")
        if summary is not None:
            summary.update(reclaimed_bytes=0, archive_count=0, free_bytes=None, disk_pressure=False,
                           warnings=["Pacman package cache is absent"])
        return 0
    if _package_transaction_active():
        report("  Pacman cache cleanup deferred: a package transaction lock is present; retry on a later setup run")
        if summary is not None:
            free, pressure = capacity()
            summary.update(reclaimed_bytes=0, archive_count=0, free_bytes=free, disk_pressure=pressure or False,
                           warnings=["Pacman cache cleanup deferred by an active package transaction"])
        return 0
    if pressure and not _under_pressure():
        report("  Pacman cache: sufficient capacity; pressure cleanup skipped")
        if summary is not None:
            free, low = capacity()
            summary.update(reclaimed_bytes=0, archive_count=0, free_bytes=free, disk_pressure=low or False,
                           warnings=[])
        return 0
    keep = PRESSURE_KEEP_VERSIONS if pressure else KEEP_VERSIONS
    age = PRESSURE_MIN_AGE_DAYS if pressure else MIN_AGE_DAYS
    cutoff = time.time() - age * 86400
    interrupted = _interrupted_downloads(cutoff)
    eligible = _eligible_archives(_surplus_archives(keep, compact=compact), cutoff)
    if not eligible and not interrupted:
        report("  Pacman cache: no old surplus downloads to prune")
        if summary is not None:
            free, low = capacity()
            summary.update(reclaimed_bytes=0, archive_count=0, free_bytes=free, disk_pressure=low or False,
                           warnings=[])
        return 0
    removed = 0
    removed_bytes = 0
    removed_archives: set[Path] = set()
    for archive in sorted(eligible.values(), key=lambda entry: (entry.path.name.endswith(".sig"), str(entry.path))):
        if dry_run:
            continue
        if archive.path.name.endswith(".sig") and archive.path.with_suffix("") not in removed_archives:
            continue
        # Finish signatures for removed archives, but stop selecting archives
        # as soon as the cache filesystem has enough bytes and inodes again.
        if pressure and not archive.path.name.endswith(".sig") and not _under_pressure():
            continue
        if not _cache_available() or _package_transaction_active():
            report("  Pacman cache cleanup deferred: cache or transaction state changed")
            break
        try:
            current = archive.path.lstat()
        except FileNotFoundError:
            continue
        if (not stat.S_ISREG(current.st_mode) or current.st_uid != 0 or current.st_nlink != 1
                or (current.st_dev, current.st_ino, current.st_atime_ns, current.st_mtime_ns, current.st_ctime_ns)
                != (archive.info.st_dev, archive.info.st_ino, archive.info.st_atime_ns, archive.info.st_mtime_ns,
                    archive.info.st_ctime_ns)):
            continue
        archive.path.unlink()
        removed_archives.add(archive.path)
        removed += 1
        removed_bytes += current.st_size
    abandoned = 0
    abandoned_bytes = 0
    for directory in [] if dry_run else interrupted:
        if not _cache_available() or _package_transaction_active():
            break
        reclaimed = _remove_interrupted_download(directory, cutoff)
        if reclaimed is not None:
            abandoned += 1
            abandoned_bytes += reclaimed
    count = len(eligible) if dry_run else removed
    size = sum(archive.info.st_size for archive in eligible.values()) if dry_run else removed_bytes
    versions = "one version, two for boot, kernel and graphics packages" if compact else f"{keep} versions"
    report(f"  Pacman cache: {'would remove' if dry_run else 'removed'} {count} old archive/signature files "
           f"({size:,} bytes), keeping {versions} and {age} days (plus installed versions)")
    if interrupted:
        # Pacman keeps these directories private, so only root can size them.
        report(f"  Interrupted pacman downloads: would check {len(interrupted)} idle directories" if dry_run else
               f"  Interrupted pacman downloads: removed {abandoned} idle directories ({abandoned_bytes:,} bytes)")
    if summary is not None:
        free, low = capacity()
        archive_count = sum(not archive.path.name.endswith(".sig") for archive in eligible.values()) if dry_run else sum(
            not path.name.endswith(".sig") for path in removed_archives
        )
        summary.update(reclaimed_bytes=size + abandoned_bytes, archive_count=archive_count, free_bytes=free,
                       disk_pressure=low or False, warnings=[])
    return count + (len(interrupted) if dry_run else abandoned)


def cleanup_cachyos_packages(config: SetupConfig) -> None:
    """Preview without sudo; run the same bounded policy as root only if needed."""
    _cleanup_packages(config, pressure=False)


def split_package_configs(output: str) -> tuple[list[str], int]:
    """Separate files needing review from regenerated mirror list backups.

    cachyos-rate-mirrors rewrites the mirror lists, so every mirror list
    package update leaves a .pacnew that needs no merge.
    """
    paths = [line for line in output.splitlines() if line]
    review = [path for path in paths if not _MIRRORLIST_BACKUP.fullmatch(path)]
    return review, len(paths) - len(review)


def report_pending_package_configs(config: SetupConfig) -> None:
    """Report pacman configuration backups without editing them."""
    if config.dry_run or is_dry_run():
        return
    print_pending_package_configs()


def print_pending_package_configs() -> None:
    try:
        result = run_captured(["/usr/bin/pacdiff", "--output", "--pacmandb", "--nocolor"],
                              env=_ENVIRONMENT, timeout=30, max_bytes=128 * 1024)
    except FileNotFoundError:
        print("  Pending package configuration not checked. Install pacman-contrib for pacdiff.")
        return
    except (OSError, subprocess.SubprocessError):
        print("  WARNING: Could not check pending package configuration. Inspect with `sudo pacdiff --output`.")
        return
    if result.returncode or (result.stderr or "").strip():
        print("  WARNING: Package configuration check was incomplete. Inspect with `sudo pacdiff --output`.")
        return
    review, mirrorlists = split_package_configs(result.stdout or "")
    if review:
        print(f"  WARNING: {len(review)} package configuration files need review. Inspect with `sudo pacdiff --output`.")
        for path in review[:10]:
            print(f"    {path!r}")
        if PACMAN_CONF_BACKUP in review:
            print("    The packaged pacman.conf can omit your CachyOS repositories. Merge changes; do not overwrite yours.")
    if mirrorlists:
        print(f"  Mirror lists: {mirrorlists} packaged copies are pending. "
              "cachyos-rate-mirrors maintains the live lists, so these need no merge.")


def recover_cachyos_package_space(config: SetupConfig) -> None:
    """Recover old downloads before installing tools on a low-capacity host."""
    if not config.dry_run and not is_dry_run() and not Path(PACSORT).is_file():
        print("  Pacman pressure cleanup unavailable until pacman-contrib is installed")
        return
    _cleanup_packages(config, pressure=True)


def _cleanup_packages(config: SetupConfig, *, pressure: bool) -> None:
    if config.dry_run or is_dry_run():
        print("  [DRY-RUN] Would check pacman downloads for " + ("low-capacity recovery" if pressure else "old surplus archives"))
        return
    if not prune_package_cache(dry_run=True, pressure=pressure):
        return
    # Root must not import from the environment or leave bytecode in the user's source.
    command = ["/usr/bin/python3", "-I", "-B", str(Path(__file__).resolve()), "--apply"]
    if pressure:
        command.append("--pressure")
    if os.geteuid() != 0:
        command.insert(0, "sudo")
    result = run(command, check=False, interactive=os.geteuid() != 0,
                 timeout=CLEANUP_COMMAND_TIMEOUT_SECONDS)
    if result.returncode:
        raise RuntimeError("Pacman cache cleanup failed; installed packages are retained. Resolve the error and rerun setup")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true")
    mode.add_argument("--dry-run", action="store_true")
    policy = parser.add_mutually_exclusive_group()
    policy.add_argument("--pressure", action="store_true", help="Below 2 GiB or 10,000 free inodes, keep one version and seven days")
    policy.add_argument("--compact", action="store_true", help="Keep one download per architecture, two for boot, kernel and graphics packages, plus installed and recent versions")
    parser.add_argument("--json", action="store_true", help="Emit a machine-readable cleanup summary")
    args = parser.parse_args()
    summary: dict[str, object] | None = {} if args.json else None
    try:
        prune_package_cache(dry_run=not args.apply, pressure=args.pressure, compact=args.compact, summary=summary)
    except (OSError, RuntimeError, ValueError) as exc:
        if summary is None:
            print(f"Error: {exc}")
        else:
            print(json.dumps({"failures": [str(exc)]}, sort_keys=True))
        return 1
    if summary is not None:
        print(json.dumps(summary, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

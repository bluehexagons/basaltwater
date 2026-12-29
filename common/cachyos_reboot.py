"""Read-only, best-effort reboot advice for an existing CachyOS workstation."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import platform
import re
import stat
import time
from typing import TYPE_CHECKING

from lib.atomic_io import read_regular_file
from lib.validation import validate_arch_package_name

if TYPE_CHECKING:
    from lib.config import SetupConfig


MODULES = Path("/usr/lib/modules")
LOCAL_DATABASE = Path("/var/lib/pacman/local")
PROC_STAT = Path("/proc/stat")
REBOOT_MARKER = Path("/run/reboot-required")
CPU_INFO = Path("/proc/cpuinfo")
NVIDIA_MODULE_VERSION = Path("/sys/module/nvidia/version")
CORE_PACKAGES = ("glibc", "systemd")
MICROCODE_PACKAGES = {"AuthenticAMD": "amd-ucode", "GenuineIntel": "intel-ucode"}
_NVIDIA_LIBRARIES = re.compile(r"nvidia(?:-[0-9]+xx)?-utils")


@dataclass(frozen=True)
class RebootNotice:
    """Signals recommend a restart; missing evidence must not become an all-clear."""

    reasons: tuple[str, ...]
    unknown: tuple[str, ...]
    modules_present: bool

    def summary(self) -> str:
        if self.reasons:
            advice = "System restart recommended because " + " and ".join(self.reasons) + "."
            return advice + (" Restart check incomplete." if self.unknown else "")
        if self.unknown:
            return "System restart status unknown. Some kernel/core-package evidence was unavailable."
        return "No kernel/core-package restart signal detected."


def _read(path: Path, limit: int = 65536) -> str:
    return read_regular_file(str(path), max_bytes=limit, label="Reboot evidence").decode("utf-8")


def _package_records(pattern: str) -> list[tuple[str, str]]:
    """Read locale-independent ALPM metadata without a package-manager process."""
    records = []
    for path in LOCAL_DATABASE.glob(pattern + "-*/desc"):
        if path.parent.is_symlink():
            raise ValueError("Symlinked package metadata")
        text = _read(path)
        names = re.findall(r"^%NAME%\n([^\n]+)$", text, re.M)
        if len(names) == 1:
            records.append((names[0], text))
    return records


def _install_time(package: str) -> int:
    validate_arch_package_name(package)
    matches = [text for name, text in _package_records(package) if name == package]
    if len(matches) != 1:
        raise ValueError("Missing or ambiguous installed package metadata")
    dates = re.findall(r"^%INSTALLDATE%\n([0-9]+)$", matches[0], re.M)
    if len(dates) != 1:
        raise ValueError("Missing package installation time")
    return int(dates[0])


def _microcode_package() -> str | None:
    """Return this processor's installed microcode package, if there is one."""
    try:
        vendor = re.search(r"^vendor_id\s*:\s*(\S+)$", _read(CPU_INFO, 4 * 1024 * 1024), re.M)
    except (OSError, ValueError, UnicodeError):
        return None
    package = MICROCODE_PACKAGES.get(vendor[1]) if vendor else None
    # Virtual machines and minimal installs do not need microcode.
    return package if package and any(LOCAL_DATABASE.glob(package + "-*/desc")) else None


def _nvidia_mismatch() -> bool:
    """Compare the loaded NVIDIA module with the libraries that must match it."""
    try:
        loaded = _read(NVIDIA_MODULE_VERSION, 256).strip()
    except FileNotFoundError:
        return False  # The proprietary or open NVIDIA module is not loaded.
    versions = []
    for name, text in _package_records("nvidia*-utils"):
        if _NVIDIA_LIBRARIES.fullmatch(name):
            versions += re.findall(r"^%VERSION%\n(?:[0-9]+:)?([^\n]+)-[^-\n]+$", text, re.M)
    if not versions:
        return False  # Libraries installed outside pacman cannot be compared.
    if not loaded or len(versions) != 1:
        raise ValueError("Ambiguous NVIDIA driver version")
    return loaded != versions[0]


def collect_reboot_notice() -> RebootNotice:
    """Observe kernel availability and core packages installed since this boot."""
    reasons: list[str] = []
    unknown: list[str] = []
    try:
        info = REBOOT_MARKER.lstat()
        if stat.S_ISREG(info.st_mode):
            reasons.append("the system has a reboot-required marker")
        else:
            unknown.append("the reboot-required marker is not a regular file")
    except FileNotFoundError:
        pass
    except OSError:
        unknown.append("the system reboot marker could not be inspected")

    try:
        if _nvidia_mismatch():
            reasons.append("the loaded NVIDIA driver does not match its installed libraries")
    except (OSError, ValueError, UnicodeError):
        unknown.append("the loaded NVIDIA driver could not be compared with its libraries")

    packages = list(CORE_PACKAGES)
    if microcode := _microcode_package():
        packages.append(microcode)
    modules_present = False
    release = platform.release()
    if not re.fullmatch(r"[A-Za-z0-9_+-][A-Za-z0-9_.+-]{0,127}", release):
        unknown.append("the running kernel release could not be validated")
    else:
        modules = MODULES / release
        try:
            info = modules.stat()
            if not stat.S_ISDIR(info.st_mode) or not (modules / "kernel").is_dir():
                raise ValueError("Invalid kernel module tree")
            modules_present = True
            # Match only the booted kernel's package, avoiding a reboot notice
            # solely because an unused alternative kernel was installed.
            package = _read(modules / "pkgbase", 256).strip()
            validate_arch_package_name(package)
            packages.append(package)
        except FileNotFoundError:
            if not modules_present:
                reasons.append("the running kernel's module directory is absent")
            else:
                unknown.append("the booted kernel's package could not be identified")
        except (OSError, ValueError, UnicodeError):
            unknown.append("the running kernel's modules or package could not be inspected")

    try:
        boots = re.findall(r"^btime ([0-9]+)$", _read(PROC_STAT, 1024 * 1024), re.M)
        now = time.time()
        if len(boots) != 1 or not 0 < int(boots[0]) <= now:
            raise ValueError("Unknown boot time")
        boot = int(boots[0])
    except (OSError, ValueError, UnicodeError):
        unknown.append("boot time is unavailable for core package checks")
    else:
        for package in dict.fromkeys(packages):
            try:
                installed = _install_time(package)
                if not 0 < installed <= now:
                    raise ValueError("Invalid package installation time")
                if installed > boot:
                    reasons.append(f"{package} was installed or updated after this boot")
            except (OSError, ValueError, UnicodeError):
                unknown.append(f"{package} installation time could not be inspected")
    return RebootNotice(tuple(reasons), tuple(unknown), modules_present)


def report_reboot_notice(config: SetupConfig) -> None:
    """Print advice at setup completion without rebooting or failing setup."""
    from lib.remote_utils import is_dry_run

    if config.dry_run or is_dry_run():
        print("  Would check CachyOS kernel/core-package restart signals at completion")
        return
    print_reboot_notice()


def print_reboot_notice() -> None:
    notice = collect_reboot_notice()
    print("  " + notice.summary())
    if notice.reasons:
        print("  Save your work and restart when convenient; Basaltwater does not reboot CachyOS.")
    if notice.unknown:
        print("  Missing evidence: " + "; ".join(notice.unknown) + ".")
    print("  This is best-effort advice; follow CachyOS update/firmware restart notices too.")

"""Install and maintain Blender's official Linux release on Debian."""

from __future__ import annotations

import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import tempfile

from lib.atomic_io import rename_path_durable, write_text_atomic
from lib.concurrency import resource_lock
from lib.config import SetupConfig
from lib.disk_utils import get_free_disk_mb
from lib.maintenance_systemd import configure_maintenance_timer
from lib.release_archive import (
    download_release_file, extract_release_archive, release_checksum, require_root_owned,
)
from lib.remote_utils import is_dry_run, is_package_installed, run
from lib.setup_directories import directory_fd


BLENDER_RELEASE_URL = "https://download.blender.org/release"
BLENDER_ROOT = "/opt/blender"
BLENDER_BINARY_LINK = "/usr/local/bin/blender"
# The same file name as the Debian package's entry, so it never appears twice.
BLENDER_DESKTOP_FILE = "/usr/local/share/applications/blender.desktop"
# The archive bundles everything except glibc, X11, audio and graphics drivers.
BLENDER_HOST_PACKAGES = (
    "ca-certificates", "curl", "libegl1", "libgl1", "libgl1-mesa-dri", "libice6", "libsm6",
    "libx11-6", "libxext6", "libxfixes3", "libxi6", "libxkbcommon0", "libxrender1",
    "mesa-vulkan-drivers",
)
MAX_ARCHIVE_BYTES = 1024 ** 3
# About 0.4 GB of archive beside 1.3 GB of extracted files, with headroom.
REQUIRED_FREE_MB = 2560
_VERSION = re.compile(r"[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}")
_DESKTOP_ENTRY = f"""[Desktop Entry]
Name=Blender
GenericName=3D modeler
Comment=3D modeling, animation, rendering and post-production
Exec={BLENDER_BINARY_LINK} %f
Icon={BLENDER_ROOT}/current/blender.svg
Terminal=false
Type=Application
MimeType=application/x-blender;
Categories=Graphics;3DGraphics;
StartupWMClass=Blender
"""


def _version_key(version: str) -> tuple[int, ...]:
    if not _VERSION.fullmatch(version):
        raise RuntimeError(f"Invalid Blender version: {version!r}")
    return tuple(map(int, version.split(".")))


def _require_supported_platform() -> None:
    machine = platform.machine()
    if platform.system() != "Linux" or machine != "x86_64":
        raise RuntimeError(f"Blender publishes Linux builds for x86_64 only; this machine is {machine or 'unknown'}")


def _fetch_index(url: str) -> str:
    return run(
        ["/usr/bin/curl", "-q", "--fail", "--silent", "--show-error", "--proto", "=https",
         "--connect-timeout", "15", "--max-time", "60", "--max-filesize", str(1024 * 1024), url],
        capture_output=True, timeout=65,
    ).stdout


def latest_blender_release() -> str:
    """Return the newest stable version whose Linux archive and checksums are published."""
    index = _fetch_index(f"{BLENDER_RELEASE_URL}/")
    series = {(int(major), int(minor)) for major, minor
              in re.findall(r'href="Blender([0-9]{1,3})\.([0-9]{1,3})/"', index)}
    # A new series can be listed before its first stable upload finishes.
    for major, minor in sorted(series, reverse=True)[:3]:
        listing = _fetch_index(f"{BLENDER_RELEASE_URL}/Blender{major}.{minor}/")
        files = set(re.findall(r'href="([^"]+)"', listing))
        patches = [int(match[1]) for name in files
                   if (match := re.fullmatch(rf"blender-{major}\.{minor}\.([0-9]{{1,3}})-linux-x64\.tar\.xz", name))
                   and f"blender-{major}.{minor}.{match[1]}.sha256" in files]
        if patches:
            return f"{major}.{minor}.{max(patches)}"
    raise RuntimeError("Blender's download index lists no stable Linux x86_64 release")


def active_blender_release() -> str | None:
    """Return the selected version without checking that it runs."""
    link = Path(BLENDER_ROOT, "current")
    if not os.path.lexists(link):
        return None
    if not link.is_symlink():
        raise RuntimeError(f"{link} is not a Basaltwater release link; move it before installing Blender")
    parent, _, version = os.readlink(link).rpartition("/")
    if parent != "releases" or not _VERSION.fullmatch(version):
        raise RuntimeError(f"{link} points outside the managed Blender releases; move it before installing Blender")
    return version


def _require_available_command() -> None:
    """Leave a person's own /usr/local/bin/blender alone."""
    target = f"{BLENDER_ROOT}/current/blender"
    if os.path.lexists(BLENDER_BINARY_LINK) and not (
        os.path.islink(BLENDER_BINARY_LINK) and os.readlink(BLENDER_BINARY_LINK) == target
    ):
        raise RuntimeError(f"{BLENDER_BINARY_LINK} was not installed by Basaltwater; move it and rerun setup")


def _verify_release(root: Path, version: str) -> None:
    """Load the executable and its libraries, and match the version it reports."""
    executable = root / "blender"
    require_root_owned(executable, label="Blender")
    environment = {key: value for key, value in os.environ.items()
                   if not key.startswith(("BLENDER_", "LD_", "PYTHON"))}
    result = run([str(executable), "--version"], capture_output=True, env=environment, timeout=60)
    first_line = result.stdout.partition("\n")[0].strip()
    if first_line not in (f"Blender {version}", f"Blender {version} LTS"):
        raise RuntimeError(f"Expected Blender {version}; the executable reported {first_line!r}")


def _release_works(root: Path, version: str) -> bool:
    if not os.path.lexists(root):
        return False
    try:
        _verify_release(root, version)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        print(f"  ⚠ Installed Blender {version} needs repair: {exc}")
        return False
    return True


def _install_release(version: str, stage: Path) -> None:
    """Download, check and run a release before moving it into place."""
    free = get_free_disk_mb(BLENDER_ROOT)
    if free < REQUIRED_FREE_MB:
        raise RuntimeError(f"Blender needs {REQUIRED_FREE_MB} MB free at {BLENDER_ROOT}; found {free} MB")
    archive_root = f"blender-{version}-linux-x64"
    base = f"{BLENDER_RELEASE_URL}/Blender{version.rpartition('.')[0]}"
    manifest, archive = stage / "checksums", stage / f"{archive_root}.tar.xz"
    download_release_file(f"{base}/blender-{version}.sha256", manifest, maximum=64 * 1024)
    digest = release_checksum(manifest, archive.name, label="Blender")
    print(f"  Downloading Blender {version} (about 400 MB)...")
    download_release_file(f"{base}/{archive.name}", archive, maximum=MAX_ARCHIVE_BYTES, max_time=3600)
    extracted = extract_release_archive(archive, stage, digest=digest, member_root=archive_root, label="Blender")
    archive.unlink()
    _verify_release(extracted, version)
    destination = Path(BLENDER_ROOT, "releases", version)
    if os.path.lexists(destination):  # A copy that failed verification.
        shutil.rmtree(destination)
    rename_path_durable(str(extracted), str(destination))


def _activate_release(version: str, stage: Path) -> None:
    link = stage / "current"
    link.symlink_to(f"releases/{version}")
    rename_path_durable(str(link), f"{BLENDER_ROOT}/current")


def _install_launchers() -> None:
    if not os.path.lexists(BLENDER_BINARY_LINK):
        os.symlink(f"{BLENDER_ROOT}/current/blender", BLENDER_BINARY_LINK)
    write_text_atomic(BLENDER_DESKTOP_FILE, _DESKTOP_ENTRY, mode=0o644)
    # Desktops find the .blend association through this cache. Headless hosts lack the tool.
    if shutil.which("update-desktop-database"):
        run(["update-desktop-database", os.path.dirname(BLENDER_DESKTOP_FILE)], check=False)


def _running_executables() -> set[str]:
    executables = set()
    for link in Path("/proc").glob("[0-9]*/exe"):
        try:
            executables.add(os.readlink(link))
        except OSError:
            continue  # The process ended, or is a kernel thread.
    return executables


def _prune_releases(active: str) -> None:
    """Keep the active release and the newest older one for rollback."""
    releases = Path(BLENDER_ROOT, "releases")
    older = sorted((entry.name for entry in releases.iterdir()
                    if _VERSION.fullmatch(entry.name) and _version_key(entry.name) < _version_key(active)),
                   key=_version_key)
    running = _running_executables() if older[:-1] else set()
    for version in older[:-1]:
        path = releases / version
        if any(executable.startswith(f"{path}/") for executable in running):
            print(f"  ⚠ Keeping Blender {version} while it is running")
            continue
        shutil.rmtree(path)
        print(f"  ✓ Removed Blender {version}")


def install_or_update_blender_release(*, allow_installed: bool = False) -> tuple[str, bool]:
    """Install the newest stable release, or keep a working one that is as new.

    With allow_installed, a failed release lookup keeps a working installation.
    """
    if os.geteuid() != 0:
        raise RuntimeError("Blender installation requires root")
    _require_supported_platform()
    root, releases = Path(BLENDER_ROOT), Path(BLENDER_ROOT, "releases")
    with directory_fd(str(releases), create=True, exact_create_mode=True):
        require_root_owned(releases, directory=True, label="Blender")
    with resource_lock("blender", BLENDER_ROOT, wait=True):
        _require_available_command()
        active = active_blender_release()
        try:
            version = latest_blender_release()
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            if not (allow_installed and active and _release_works(releases / active, active)):
                raise
            print(f"  ⚠ Could not check for a newer Blender; keeping {active}: {exc}")
            version = active
        if active and _version_key(active) > _version_key(version):
            print(f"  ✓ Keeping installed Blender {active}; the newest published release is {version}")
            version = active
        changed = active != version
        # An interrupted run can leave a partial download. The lock makes these safe to remove.
        for leftover in root.glob(".stage-*"):
            shutil.rmtree(leftover)
        with tempfile.TemporaryDirectory(prefix=".stage-", dir=root) as temporary:
            if not _release_works(releases / version, version):
                _install_release(version, Path(temporary))
                changed = True
            if active != version:
                _activate_release(version, Path(temporary))
        _install_launchers()
        _prune_releases(version)
    print(f"  ✓ Blender {version} {'installed' if changed else 'already up to date'}")
    return version, changed


def _remove_debian_blender(config: SetupConfig) -> None:
    """Retire the older package that Basaltwater used to install."""
    if "blender" in (config.apt_packages or ()) or not is_package_installed("blender"):
        return
    # dpkg refuses if another package needs Blender, where apt-get would remove both.
    result = run(["dpkg", "--remove", "blender", "blender-data"], check=False, capture_output=True)
    if result.returncode == 0:
        print("  ✓ Removed Debian's older Blender package")
    else:
        print(f"  ⚠ Debian's older Blender package is still installed. {BLENDER_BINARY_LINK} runs the new release.")


def preflight_blender(config: SetupConfig) -> None:
    """Refuse an unsupported machine or command before setup changes anything."""
    del config
    _require_supported_platform()
    _require_available_command()


def install_blender(config: SetupConfig) -> None:
    """Install the newest official Blender for graphical and headless use."""
    if is_dry_run():
        print("  [DRY-RUN] Would install the latest stable Blender release")
        return
    _require_supported_platform()
    _require_available_command()
    run(["apt-get", "-o", "DPkg::Lock::Timeout=60", "install", "-y", "-qq", "--no-install-recommends",
         *BLENDER_HOST_PACKAGES])
    install_or_update_blender_release(allow_installed=True)
    _remove_debian_blender(config)


def configure_auto_update_blender(config: SetupConfig) -> None:
    """Follow new stable Blender releases weekly."""
    del config
    if not configure_maintenance_timer(
        service_name="auto-update-blender",
        service_desc="Auto-update Blender",
        timer_desc="Auto-update Blender weekly",
        script_path="/opt/basaltwater/common/service_tools/auto_update_blender.py",
        schedule="Sun *-*-* 07:30:00",
        randomized_delay="2h",
        check_path=BLENDER_BINARY_LINK,
        check_name="Blender",
        purpose="auto-update",
    ):
        raise RuntimeError("Blender auto-update timer failed verification")

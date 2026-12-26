"""Enable the package-owned Sunshine service in the existing KDE session."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import stat
import time

from common.cachyos_steps import _directory, _home
from lib.atomic_io import write_text_atomic
from lib.config import SetupConfig
from lib.machine_state import can_manage_system_services
from lib.remote_utils import is_dry_run, run
from lib.validation import validate_filesystem_path


SERVICE = "app-dev.lizardbyte.app.Sunshine.service"
UNIT = "/usr/lib/systemd/user/" + SERVICE
_VENDOR_DROPIN_PATTERN = re.compile(
    r"^/usr/lib/systemd/user/(?:service|app-\.service|"
    + re.escape(SERVICE)
    + r")\.d/[A-Za-z0-9][A-Za-z0-9._+-]*\.conf$"
)
_VENDOR_DROPIN_PACKAGES = frozenset({"systemd", "sunshine"})


def _dropins_are_vendor_owned(raw_dropins: str) -> bool:
    """Allow only package-owned vendor drop-ins under /usr/lib/systemd/user/."""
    if not raw_dropins.strip():
        return True
    for dropin in raw_dropins.split():
        if not _VENDOR_DROPIN_PATTERN.fullmatch(dropin) or ".." in Path(dropin).parts:
            return False
        if Path(dropin).is_symlink():
            return False
        owner = run(["pacman", "-Qqo", "--", dropin], check=False, capture_output=True, timeout=15)
        if owner.returncode != 0 or owner.stdout.strip() not in _VENDOR_DROPIN_PACKAGES:
            return False
    return True


def _config_path(home: Path) -> Path | None:
    """Resolve the package service's config root from its user manager."""
    result = run([
        "busctl", "--user", "--json=short", "get-property", "org.freedesktop.systemd1",
        "/org/freedesktop/systemd1", "org.freedesktop.systemd1.Manager", "Environment",
    ], check=False, capture_output=True, timeout=15)
    try:
        payload = json.loads(result.stdout) if result.returncode == 0 else {}
        values = payload.get("data") if isinstance(payload, dict) and payload.get("type") == "as" else None
        if not isinstance(values, list) or not all(isinstance(item, str) and "=" in item for item in values):
            raise ValueError
        environment = dict(item.split("=", 1) for item in values)
    except (TypeError, ValueError):
        raise RuntimeError("Could not read the user manager's Sunshine configuration environment") from None
    default = home / ".config"
    root = Path(environment.get("CONFIGURATION_DIRECTORY") or environment.get("XDG_CONFIG_HOME") or default)
    if not root.is_absolute() or ".." in root.parts:
        raise ValueError("Sunshine configuration root must be an absolute path without parent traversal")
    path = root / "sunshine/sunshine.conf"
    validate_filesystem_path(str(path))
    for parent in reversed(path.parents):
        try:
            info = parent.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError("Unsafe Sunshine configuration directory")
        if (parent.is_relative_to(home) or parent in (root, path.parent)) and info.st_uid != os.getuid():
            raise ValueError("Sunshine configuration directories must belong to the desktop user")
    # Creating the destination would prevent Sunshine from migrating the legacy
    # directory (which may contain the owner's existing credentials and apps).
    legacy = default / "sunshine"
    if (root != default and environment.get("SUNSHINE_MIGRATE_CONFIG") == "1"
            and not path.parent.exists() and legacy.exists()):
        return None
    if path.exists() or path.is_symlink():
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_size > 65536:
            raise ValueError("Sunshine configuration must be an owned regular file of at most 64 KiB")
    return path


def preflight(config: SetupConfig) -> Path | None:
    if not can_manage_system_services(config.machine_type):
        raise ValueError("This machine cannot manage Sunshine's user service")
    result = run(["systemctl", "--user", "is-active", "graphical-session.target"],
                 check=False, capture_output=True, timeout=15)
    if result.returncode or result.stdout.strip() != "active":
        raise ValueError("Sunshine setup requires an active KDE graphical session")
    return _config_path(_home(config))


def _default_intel_encoder(path: Path) -> None:
    """Prefer verified VA-API on Intel when no encoder was explicitly selected."""
    previous = path.read_text() if path.exists() else ""
    if re.search(r"^\s*encoder\s*=", previous, re.M):
        return
    try:
        vendors = {node.read_text().strip().lower() for node in
                   Path("/sys/class/drm").glob("renderD[0-9]*/device/vendor")}
    except OSError:
        return
    if vendors != {"0x8086"}:
        return
    from lib.cachyos_doctor import _probe
    from lib.cachyos_health import collect_sunshine_health

    observations = collect_sunshine_health(_probe, os.getuid(), bus_ready=False)
    if not any(name == "graphics.sunshine-vaapi" and state == "available" for name, state, _ in observations):
        print("  Intel VA-API encoding unverified; retain automatic encoder selection and inspect vainfo")
        return
    _directory(path.parent)
    mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else 0o600
    write_text_atomic(str(path), previous + ("\n" if previous and not previous.endswith("\n") else "") +
                      "# Basaltwater default: prefer verified Intel VA-API before Vulkan probing\nencoder = vaapi\n", mode=mode)
    print("  Sunshine: selected verified Intel VA-API; other settings retained")


def _startup_error(since: int) -> RuntimeError:
    """Classify this start attempt without copying private journal text into reports."""
    from lib.cachyos_doctor import _probe

    status, output = _probe([
        "/usr/bin/journalctl", "--user", "--unit=" + SERVICE, "--boot",
        f"--since=@{since}", "--lines=80", "--no-pager", "--output=cat",
        "--grep=libva|Couldn't initialize va display|Couldn't find any working encoder",
    ], os.getuid())
    detail = "Inspect encoder/capture settings locally. "
    if (status == "ok" and re.search(
            r"libva info: Trying to open /[^\s]*build-deps/[^\s]*/libva/lib/dri/", output)
            and "Couldn't initialize va display" in output):
        detail = (
            "Sunshine's bundled libva searched a build-time driver directory and VA-API initialization failed. "
            "Replace or rebuild the native sunshine package with the correct system driver path (/usr/lib/dri). "
            "System vainfo success and encoder = vaapi alone do not repair this package failure. "
        )
    return RuntimeError(
        "Sunshine did not start or remain stable. " + detail +
        f"Inspect journalctl --user -u {SERVICE} -b -n 100 --no-pager, then rerun setup."
    )


def configure(config: SetupConfig) -> None:
    if config.dry_run or is_dry_run():
        print("  Would enable Sunshine at KDE login and start its user service; normal quit stays stopped")
        return
    path = preflight(config)
    result = run(["systemctl", "--user", "show", SERVICE, "--property=LoadState",
                  "--property=FragmentPath", "--property=DropInPaths", "--property=Restart",
                  "--property=ActiveState"], capture_output=True, timeout=15)
    values = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
    if (set(values) != {"LoadState", "FragmentPath", "DropInPaths", "Restart", "ActiveState"}
            or values["LoadState"] != "loaded" or values["FragmentPath"] != UNIT
            or not _dropins_are_vendor_owned(values["DropInPaths"])
            or values["Restart"] not in {"no", "on-failure"}):
        raise RuntimeError("Resolve masked, overridden, or custom Sunshine units before setup; existing units retained")
    for target in (UNIT, "/usr/bin/sunshine"):
        owner = run(["pacman", "-Qqo", "--", target], capture_output=True, timeout=15)
        if owner.stdout.strip() != "sunshine":
            raise RuntimeError("Sunshine unit and executable must belong to the native sunshine package")
    if values["ActiveState"] != "active":
        if path is None:
            print("  Sunshine configuration migration requested; leaving encoder settings to Sunshine")
        else:
            _default_intel_encoder(path)
    since = int(time.time())
    run(["systemctl", "--user", "reset-failed", SERVICE], timeout=15)
    try:
        result = run(["systemctl", "--user", "enable", "--now", SERVICE],
                     check=False, capture_output=True, timeout=30)
    except TimeoutError:
        raise _startup_error(since) from None
    if result.returncode:
        raise _startup_error(since)
    stable = 0
    previous = None
    for attempt in range(12):
        result = run(["systemctl", "--user", "show", SERVICE, "--property=ActiveState",
                      "--property=MainPID", "--property=InvocationID", "--property=Result"],
                     capture_output=True, check=False, timeout=15)
        lines = result.stdout.splitlines()
        state = dict(line.split("=", 1) for line in lines if "=" in line)
        known = (result.returncode == 0 and len(lines) == 4
                 and set(state) == {"ActiveState", "MainPID", "InvocationID", "Result"})
        running = (known and state["ActiveState"] == "active" and state["Result"] == "success"
                   and re.fullmatch(r"[1-9][0-9]{0,9}", state["MainPID"])
                   and re.fullmatch(r"[0-9a-f]{32}", state["InvocationID"])
                   and state["InvocationID"] != "0" * 32)
        current = (state["MainPID"], state["InvocationID"]) if running else None
        stable = stable + 1 if current is not None and current == previous else 1 if running else 0
        previous = current
        if stable >= 3:
            break
        if (known and state["ActiveState"] == "failed") or attempt == 11:
            raise _startup_error(since)
        time.sleep(1)
    enabled = run(["systemctl", "--user", "is-enabled", SERVICE],
                  capture_output=True, timeout=15)
    if enabled.stdout.strip() != "enabled":
        raise RuntimeError("Sunshine login startup could not be verified")
    print("  Sunshine active and enabled at KDE login; quit the tray app or stop its user service to pause")
    print("  Pair Moonlight through local Sunshine administration and verify video, audio, and input")

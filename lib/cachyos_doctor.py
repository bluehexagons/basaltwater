"""Read-only CachyOS qualification prerequisites; never activate desktop control."""

from __future__ import annotations

import argparse
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import platform
import pwd
import re
import stat
import subprocess
import shutil

from lib.antigravity import DISABLE_AUTO_UPDATE, parse_version as parse_antigravity_version
from lib.cachyos import is_cachyos
from lib.package_update_errors import strip_pacman_sync_db_stderr
from lib.streamed_process import run_streamed
from lib.validation import validate_arch_package_name
from lib.validators import validate_username


SCHEMA_VERSION = 1
PROBE_TIMEOUT = 3.0
OUTPUT_LIMIT = 16384
# These terminal-only version queries do not create a graphics context or run
# project code. Keep GUI applications and Xvfb on presence-only discovery.
DEVELOPMENT_VERSION_COMMANDS = frozenset((
    "cc", "clang", "clang-format", "clang-tidy", "llvm-symbolizer",
))
BROWSER_PACKAGES = (
    "chromium", "firefox", "cachy-browser", "librewolf", "librewolf-bin", "brave-bin", "brave-origin-bin",
)
PACKAGES = (
    "plasma-workspace", "kwin", "wayland", "pipewire", "wireplumber",
    "xdg-desktop-portal", "xdg-desktop-portal-kde", "at-spi2-core",
    "python-gobject", "t3code-bin", *BROWSER_PACKAGES,
    "gstreamer", "gst-plugins-base", "gst-plugin-pipewire", "gtk3", "libxkbcommon",
)
_NAME = re.compile(r"[a-z][a-z0-9_.-]{0,63}", re.ASCII)
_VERSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9.:+_~\-]{0,127}", re.ASCII)
_INVALID_SAVED_SELECTION = object()


@dataclass(frozen=True)
class CapabilityResult:
    """Versioned metadata contract, independent of package/setup success.

    None means unknown, not false. An observation is not live qualification.
    Consumers must reject unknown schemas rather than guessing field meaning.
    """

    name: str
    state: str
    reason: str
    owner: str
    session: str
    observed_at: str
    selected: bool | None = None
    origin: str = "user-session"
    interactive_required: bool | None = None
    sensitivity: str = "metadata"
    last_verified: str | None = None
    version: str | None = None
    schema_version: int = SCHEMA_VERSION

    def __post_init__(self) -> None:
        if type(self.schema_version) is not int or self.schema_version != SCHEMA_VERSION:
            raise ValueError("Unsupported CachyOS capability schema")
        if not isinstance(self.name, str) or not _NAME.fullmatch(self.name):
            raise ValueError("Invalid capability name")
        if self.state not in ("available", "deferred", "failed"):
            raise ValueError("Invalid capability state")
        if not isinstance(self.owner, str) or not validate_username(self.owner):
            raise ValueError("Invalid capability owner")
        if self.session not in ("wayland", "x11", "unknown", "absent"):
            raise ValueError("Invalid session type")
        if self.origin not in ("user-session", "portal", "t3-preview"):
            raise ValueError("Invalid capability origin")
        if self.sensitivity != "metadata":
            raise ValueError("Doctor records may contain metadata only")
        if (not isinstance(self.reason, str) or not 1 <= len(self.reason) <= 512
                or any(ord(char) < 32 or ord(char) == 127 for char in self.reason)):
            raise ValueError("Invalid capability reason")
        for value in (self.selected, self.interactive_required):
            if value is not None and type(value) is not bool:
                raise ValueError("Expected a boolean or unknown capability field")
        for index, value in enumerate((self.observed_at, self.last_verified)):
            if index == 1 and value is None:
                continue
            if not isinstance(value, str) or len(value) > 40:
                raise ValueError("Invalid capability timestamp")
            try:
                parsed = datetime.fromisoformat(value)
            except ValueError as exc:
                raise ValueError("Invalid capability timestamp") from exc
            if parsed.tzinfo is None:
                raise ValueError("Capability timestamps require a timezone")
        if self.version is not None and (
            not isinstance(self.version, str) or not _VERSION.fullmatch(self.version)
        ):
            raise ValueError("Invalid package version")

    def to_dict(self) -> dict[str, object]:
        return asdict(self)

    @classmethod
    def from_dict(cls, value: dict[str, object]) -> CapabilityResult:
        """Require a complete record; reject additional fields and older schemas."""
        if not isinstance(value, dict) or set(value) != set(cls.__dataclass_fields__):
            raise ValueError("Invalid capability record fields")
        return cls(**value)


class _OutputLimitError(RuntimeError):
    pass


def _valid_package_query(targets: list[str], code: int, output: str, diagnostics: str) -> bool:
    """Account for each target, including absent packages in a mixed query."""
    rows = output.splitlines()
    if code == 0:
        return not diagnostics and len(rows) == len(targets)
    if code != 1 or not diagnostics:
        return False
    # A provider may appear once per alias. Count rows, but never accept a
    # missing-package diagnostic for a name also reported as installed.
    present = {line.partition(" ")[0] for line in rows}
    allowed = {f"error: package '{name}' was not found" for name in targets if name not in present}
    errors = diagnostics.splitlines()
    return (len(rows) + len(errors) == len(targets)
            and len(set(errors)) == len(errors) and set(errors) <= allowed)


def _probe(command: list[str], uid: int) -> tuple[str, str]:
    """Bound elapsed time and memory; never include raw errors in reports."""
    output: list[str] = []
    errors: list[str] = []
    size = 0

    def collect(chunk: str) -> None:
        nonlocal size
        size += len(chunk.encode("utf-8"))
        if size > OUTPUT_LIMIT:
            raise _OutputLimitError
        output.append(chunk)

    def collect_error(chunk: str) -> None:
        nonlocal size
        size += len(chunk.encode("utf-8"))
        if size > OUTPUT_LIMIT:
            raise _OutputLimitError
        errors.append(chunk)

    # Local read-only pacman queries (-Q/-Qq/-Qqo) still read /etc/pacman.conf
    # and may emit sync-DB signature errors to stderr while returning valid
    # local package inventory on stdout. Keep stderr separate so known sync-DB
    # noise cannot taint local inventory, while failing closed on any other stderr.
    local_pacman_query = (
        len(command) >= 2
        and command[0] == "/usr/bin/pacman"
        and command[1] in {"-Q", "-Qq", "-Qqo"}
    )

    # Do not inherit proxies, remote bus addresses, loaders, or personal PATH.
    runtime = f"/run/user/{uid}"
    environment = {
        "PATH": "/usr/bin:/bin", "LC_ALL": "C", "SYSTEMD_PAGER": "cat",
        "SYSTEMD_COLORS": "0", "XDG_RUNTIME_DIR": runtime,
        "DBUS_SESSION_BUS_ADDRESS": f"unix:path={runtime}/bus",
        "COREPACK_ENABLE_NETWORK": "0", "COREPACK_ENABLE_PROJECT_SPEC": "0",
    }
    stream_kwargs: dict[str, object] = {
        "timeout": PROBE_TIMEOUT,
        "on_output": collect,
        "env": environment,
        "cwd": "/",
    }
    update_query = command == ["/usr/bin/pacman", "-Qu"]
    if local_pacman_query or update_query:
        stream_kwargs["on_error"] = collect_error
    try:
        code = run_streamed(command, **stream_kwargs)
    except FileNotFoundError:
        return "missing", ""
    except _OutputLimitError:
        return "output-limit", ""
    except (OSError, RuntimeError, subprocess.SubprocessError):
        return "error", ""
    text = "".join(output)
    if update_query:
        # Sync database errors invalidate the update count even on exit zero.
        if errors:
            return "error", ""
        if code == 1 and not text:
            return "ok", ""
    if local_pacman_query:
        diagnostics = strip_pacman_sync_db_stderr("".join(errors))
        if command[1:3] == ["-Q", "--"] and len(command) > 4:
            if not _valid_package_query(command[3:], code, text, diagnostics):
                return "error", ""
            return "ok", text
        if diagnostics:
            return "error", ""
    return ("ok" if code == 0 else "error"), text if code == 0 else ""


def _package_versions(packages: Iterable[str], uid: int) -> dict[str, str]:
    """Read only named packages, once per report. Discard ambiguous inventory."""
    names = dict.fromkeys(validate_arch_package_name(name) for name in packages)
    if not names:
        return {}
    status, output = _probe(["/usr/bin/pacman", "-Q", "--", *names], uid)
    if status != "ok":
        return {}
    versions = {}
    for line in output.splitlines():
        name, _, version = line.partition(" ")
        if not _VERSION.fullmatch(version) or (name in versions and versions[name] != version):
            return {}
        # Pacman resolves provides, so both Material Maker targets can name
        # the same installed package. Credit only the actual package name.
        if name in names:
            versions[name] = version
    return versions


def _owned_socket(path: Path, uid: int) -> bool:
    try:
        info = path.lstat()
        parent = path.parent.lstat()
        return (stat.S_ISSOCK(info.st_mode) and info.st_uid == uid
                and stat.S_ISDIR(parent.st_mode) and parent.st_uid == uid
                and not parent.st_mode & 0o022)
    except OSError:
        return False


def _observed_version(status: str, output: str) -> str | None:
    """Retain a version token only; failed probes and raw tool output stay private."""
    if status != "ok":
        return None
    match = re.search(r"(?<![0-9.])\d+\.\d+(?:\.\d+)?[a-zA-Z0-9.+_-]*",
                      output[:512], re.ASCII)
    return match[0] if match and _VERSION.fullmatch(match[0]) else None


def saved_selection():
    """Return saved setup, None when absent, or a sentinel when unusable."""
    from lib.cachyos_refresh import _record_path, load_saved_setup

    try:
        _record_path().lstat()
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return _INVALID_SAVED_SELECTION

    try:
        return load_saved_setup()[1]
    except (OSError, KeyError, UnicodeError, ValueError):
        return _INVALID_SAVED_SELECTION


def collect_cachyos_doctor(*, config=None) -> dict[str, object]:
    """Observe this account only, without reading UI contents or starting services."""
    uid = os.getuid()
    owner = pwd.getpwuid(uid).pw_name
    observed_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    session = os.environ.get("XDG_SESSION_TYPE", "absent")
    if session not in ("wayland", "x11", "absent"):
        session = "unknown"
    records: list[CapabilityResult] = []
    input_environment = None

    def record(name: str, state: str, reason: str, **kwargs: object) -> None:
        records.append(CapabilityResult(name, state, reason, owner, session,
                                        observed_at, **kwargs))

    supported = is_cachyos() and platform.machine() == "x86_64"
    if not supported or uid == 0 or os.geteuid() != uid:
        record("host", "deferred",
               "Run as the existing desktop user on CachyOS x86_64; no desktop probes ran.")
    else:
        if config is None:
            config = saved_selection()
            if config is _INVALID_SAVED_SELECTION:
                config = None
                record("configuration.saved-setup", "failed",
                       "Saved setup record is unreadable or invalid; inspect it locally and rerun setup with your desired flags.")
        home = Path(pwd.getpwuid(uid).pw_dir)
        selected_packages = dict.fromkeys(BROWSER_PACKAGES, False)
        software = []
        if config is not None:
            from common.cachyos_software import selected_software
            from common.cachyos_steps import CACHYOS_AUTOMATION_PACKAGES, required_cachyos_packages

            selected_packages["t3code-bin"] = config.t3code_desktop
            selected_packages.update(dict.fromkeys(CACHYOS_AUTOMATION_PACKAGES, False))
            selected_packages.update(dict.fromkeys(required_cachyos_packages(config), True))
            software = selected_software(config)
        native_packages = dict.fromkeys((*PACKAGES, *selected_packages))
        aur_packages = [package for _, alternatives in software for package in alternatives]
        versions = _package_versions((*native_packages, *aur_packages), uid)
        if config is not None:
            from common.cachyos_steps import (
                CACHYOS_DESKTOP_PACKAGES, _tool_path,
                CACHYOS_SYSADMIN_PACKAGES, CACHYOS_AV_COMMANDS, CACHYOS_GL_COMMANDS,
                CACHYOS_AUDIO_COMMANDS, CACHYOS_BASELINE_COMMANDS,
            )
            from common.cachyos_development import (
                GAME_DEV_COMMANDS, GAME_DEV_MODULES, PROJECT_BUILT_MODULES,
                PROJECT_MODULE_SEARCH, nvm_script,
            )

            tool_path = _tool_path(home)
            observed_commands = set()
            if config.install_game_dev:
                for command in GAME_DEV_COMMANDS:
                    if command == "python" and config.install_python:
                        continue  # The language selection performs its version probe below.
                    executable = shutil.which(command, path=tool_path)
                    available = executable is not None
                    version = None
                    if executable and command in DEVELOPMENT_VERSION_COMMANDS:
                        status, output = _probe([executable, "--version"], uid)
                        version = _observed_version(status, output)
                    observed_commands.add(command)
                    record("tool." + command.lower(), "available" if available else "failed",
                           "Selected development command found; project behavior not tested." if available
                           else "Selected development command missing; rerun --game-dev.",
                           selected=True, version=version)
                for module in GAME_DEV_MODULES:
                    status, output = _probe(["/usr/bin/pkg-config", "--modversion", module], uid)
                    version = output.strip() if status == "ok" and _VERSION.fullmatch(output.strip()) else None
                    record("native." + module, "available" if version else "failed",
                           "System pkg-config module found; project version requirements are checked by its doctor."
                           if version else "System pkg-config module unavailable; rerun --game-dev and run the project's doctor.",
                           selected=True, version=version)
                for module in PROJECT_BUILT_MODULES:
                    status, output = _probe(
                        ["/usr/bin/pkg-config", PROJECT_MODULE_SEARCH, "--modversion", module], uid,
                    )
                    version = output.strip() if status == "ok" and _VERSION.fullmatch(output.strip()) else None
                    record("native." + module, "available" if version else "deferred",
                           "Project-built pkg-config module found; project version requirements are checked by its doctor."
                           if version else "Project-built module not found; run the project's bootstrap "
                           "(Antistatic: npm run bootstrap:linux, which uses sudo).",
                           selected=True, version=version)
            if config.install_node_versions:
                status, output = "missing", ""
                try:
                    script = nvm_script(Path(pwd.getpwuid(uid).pw_dir))
                    if script.is_file():
                        status, output = _probe([
                            "/usr/bin/env", "NVM_DIR=" + str(script.parent), "/bin/bash",
                            "--noprofile", "--norc", "-c", '. "$1" --no-use && nvm --version',
                            "basaltwater-cachyos-nvm", str(script),
                        ], uid)
                except (OSError, ValueError):
                    pass
                version = output.strip() if status == "ok" and _VERSION.fullmatch(output.strip()) else None
                record("tool.nvm", "available" if version else "failed",
                       "User-local NVM loaded; use basaltw node status in each project to check its runtime."
                       if version else "User-local NVM missing, unsafe, or unloadable; inspect ~/.nvm and rerun --node-versions.",
                       selected=True, version=version)
            aur_owners: dict[str, str | None] = {}
            for command, packages in software:
                owner_package = next((name for name in packages if name in versions), None)
                aur_owners[command] = owner_package
                version = versions[owner_package] if owner_package else None
                record("software." + command, "available" if version else "failed",
                       "Selected package installed; application and publishing behavior not tested."
                       if version else "Selected package missing or query inconclusive; inspect its original package manager.",
                       selected=True, version=version)

            native_commands = [command for field, command, _ in CACHYOS_DESKTOP_PACKAGES
                               if getattr(config, field)]
            native_commands.extend(aur_owners)
            for enabled, selected_commands in (
                (config.install_av_tools, CACHYOS_AV_COMMANDS),
                (config.install_audio_tools, CACHYOS_AUDIO_COMMANDS),
                (config.install_gl_tools, CACHYOS_GL_COMMANDS),
                (config.install_sysadmin_tools, tuple(command for command, _ in CACHYOS_SYSADMIN_PACKAGES)),
                (config.install_sunshine, ("sunshine",)),
                (config.install_moonlight, ("moonlight",)),
            ):
                if enabled:
                    native_commands.extend(selected_commands)
            # Presence checks never launch GUI apps, capture, scanners, or
            # SteamCMD (even its version/quit probes can initialize user state).
            for command in dict.fromkeys(native_commands):
                if command in observed_commands:
                    continue
                executable = shutil.which(command, path=tool_path)
                if executable and command in aur_owners:
                    status, package_owner = _probe(["/usr/bin/pacman", "-Qqo", "--", executable], uid)
                    owned = status == "ok" and package_owner.strip() == aur_owners[command]
                    record("tool." + command, "available" if owned else "failed",
                           "Selected package owns the executable. Application behavior untested."
                           if owned else "Could not verify executable ownership. Check the selected package and PATH.",
                           selected=True)
                    continue
                available = executable is not None
                record("tool." + command, "available" if available else "failed",
                       "Selected native command found; application, media, graphics, and network behavior not tested."
                       if available else "Selected native command missing; inspect PATH and its original package manager.",
                       selected=True)
            commands = [*config.selected_agent_tools(), *CACHYOS_BASELINE_COMMANDS]
            if config.install_node:
                commands += ["node", "npm", "pnpm"]
            if config.install_python:
                commands += ["python", "uv"]
            if config.install_git_lfs:
                commands.append("git-lfs")
            if config.install_go:
                commands.append("go")
            if config.install_godot:
                commands.append("godot")
            for command in commands:
                if command == "antigravity":
                    executable = shutil.which("agy", path=tool_path)
                    version = None
                    if executable:
                        status, output = _probe(
                            ["/usr/bin/env", f"{DISABLE_AUTO_UPDATE}=true", executable, "--version"], uid,
                        )
                        if status == "ok":
                            candidate = parse_antigravity_version(output)
                            if candidate and _VERSION.fullmatch(candidate):
                                version = candidate
                    record("tool.antigravity", "available" if version else "failed",
                           "agy passed its version check; sign-in unverified." if version
                           else "agy is missing or its version check failed; inspect the existing install.",
                           selected=True, version=version)
                    continue
                executable = shutil.which(command, path=tool_path)
                status, output = _probe([executable, "version" if command == "go" else "--version"], uid) if executable else ("missing", "")
                version = _observed_version(status, output)
                record("tool." + command, "available" if status == "ok" else "failed",
                       "Selected executable passed its version check." if status == "ok"
                       else "Selected executable missing or version check failed; rerun setup or inspect its original manager.",
                       selected=True, version=version)
        record("host", "available", "CachyOS x86_64 detected; live qualification is recorded separately.")
        runtime = Path(f"/run/user/{uid}")
        bus_ready = _owned_socket(runtime / "bus", uid)
        from lib.cachyos_input import collect_input_environment

        input_environment = collect_input_environment(lambda command: _probe(command, uid), bus_ready=bus_ready)
        keyboard = input_environment["keyboard"]
        record("session.keyboard", "available" if keyboard["state"] == "observed" else "deferred",
               "KDE layout snapshot observed; see input_environment. OS composition and application delivery are unverified."
               if keyboard["state"] == "observed" else "KDE layout unknown; inspect input_environment and the existing session's keyboard settings.")
        record("session.bus", "available" if bus_ready else "deferred",
               "Owned user bus socket exists; service health is checked separately." if bus_ready else
               "User bus socket unavailable or unsafe; log into KDE as this user.")
        display = os.environ.get("WAYLAND_DISPLAY", "")
        # Accept only a socket in the canonical user runtime directory. Never
        # inspect a path supplied by another session or an arbitrary environment.
        display_valid = bool(re.fullmatch(r"wayland-[0-9]{1,6}", display))
        wayland_ready = session == "wayland" and display_valid and _owned_socket(runtime / display, uid)
        record("session.wayland", "available" if wayland_ready else "deferred",
               "Owned Wayland socket exists; active compositor and rendering are not verified." if wayland_ready else
               "Run from a KDE Wayland terminal with its owned Wayland socket.")
        if wayland_ready and bus_ready:
            from desktop.display_power import display_power
            power = display_power(probe=lambda command: _probe(command, uid))
            state = power["state"]
            reason = ("Reported displays are on; rendering and window creation remain unverified." if state == "on" else
                      "A reported display is asleep; SDL/window creation may stall. When agent control is enabled, use basaltw desktop --native wake, then recapture."
                      if state in ("off", "mixed") else power["reason"])
            record("session.display-power", "available" if state == "on" else "deferred", f"DPMS {state}. {reason}")
        else:
            record("session.display-power", "deferred", "Display power unknown; run doctor from the existing KDE Wayland session.")

        installed_browsers = []
        for package in native_packages:
            version = versions.get(package)
            selected = selected_packages.get(package)
            record(f"package.{package}", "available" if version else "failed" if selected else "deferred",
                   "Native package installed; this does not verify application behavior." if version else
                   "Not selected by setup; package absent or query inconclusive." if selected is False else
                   "Selected package missing or query inconclusive; inspect pacman locally." if selected else
                   "Package unavailable or query inconclusive; inspect pacman locally if needed.",
                   version=version, selected=selected)
            if version and package in BROWSER_PACKAGES:
                installed_browsers.append(package)

        record("browser.native", "available" if installed_browsers else "deferred",
               "Native browser package detected; launch, default selection, and automation are not verified."
               if installed_browsers else
               "No recognized native browser package observed; custom installations may still be usable.")

        for name, bus_name in (
            ("session.portal", "org.freedesktop.portal.Desktop"),
            ("session.accessibility", "org.a11y.Bus"),
            ("session.kwin", "org.kde.KWin"),
        ):
            status, output = ("missing", "")
            if bus_ready:
                status, output = _probe([
                    "/usr/bin/busctl", "--user", "--timeout=2", "call",
                    "org.freedesktop.DBus", "/org/freedesktop/DBus",
                    "org.freedesktop.DBus", "NameHasOwner", "s", bus_name,
                ], uid)
            active = status == "ok" and output.strip() == "b true"
            record(name, "available" if active else "deferred",
                   "Bus name already owned; interfaces and permissions are not verified." if active else
                   "Bus owner not observed; log into KDE and inspect the service locally. Doctor will not activate it.")

        for name, unit in (
            ("session.systemd", "default.target"),
            ("session.pipewire", "pipewire.service"),
            ("session.wireplumber", "wireplumber.service"),
        ):
            status, output = ("missing", "")
            if bus_ready:
                status, output = _probe([
                    "/usr/bin/systemctl", "--user", "--no-pager", "is-active", unit,
                ], uid)
            active = status == "ok" and output.strip() == "active"
            record(name, "available" if active else "deferred",
                   "User unit active. Functional readiness is unverified." if active else
                   "User unit not observed active. Inspect with systemctl --user.")

        from lib.cachyos_health import (
            collect_host_health, collect_network_health, collect_package_config_health, collect_ssh_health,
            collect_sunshine_health, collect_t3_service_health, collect_t3_storage_health,
            collect_weekly_cleanup_health,
        )

        web = bool(config and config.web_interfaces)
        desktop = bool(config and config.t3code_desktop)
        for name, state, reason in collect_t3_service_health(_probe, uid, bus_ready=bus_ready, web=web, desktop=desktop):
            selected = web if config is not None and name != "service.t3code-upstream" else None
            record(name, state, reason, selected=selected)

        if web or desktop:
            from common.cachyos_t3 import collect_completion_health

            if completion := collect_completion_health(home):
                state, reason = completion
                record("configuration.t3-completion", state, reason, selected=True)

        if config is not None and config.install_ssh is not None:
            for name, state, reason in collect_ssh_health(_probe, uid, enabled=config.install_ssh):
                record(name, state, reason, selected=config.install_ssh)
        if config is not None and config.install_sunshine:
            for name, state, reason in collect_sunshine_health(_probe, uid, bus_ready=bus_ready):
                record(name, state, reason, selected=True)
        if config is not None and config.t3code_desktop:
            from common.cachyos_t3 import desktop_package_issue
            from common.cachyos_t3_desktop import collect_autostart_health

            def desktop_owner(path: str) -> str | None:
                status, output = _probe(["/usr/bin/pacman", "-Qqo", "--", path], uid)
                return output.strip() if status == "ok" else None

            state, reason = collect_autostart_health(home)
            record("startup.t3code-desktop", state, reason, selected=True)
            issue = desktop_package_issue(desktop_owner)
            record("tool.t3code", "failed" if issue else "available",
                   issue or "Verified the T3 launcher, AppRun and Electron executable without launching the app.",
                   selected=True)
            for name, state, reason in collect_t3_storage_health(home, uid):
                record(name, state, reason, selected=True)
        if config is not None and config.notify_specs:
            from lib.cachyos_notification_state import collect_notification_health

            state, reason = collect_notification_health(config)
            record("notifications.webhook", state, reason, selected=True)

        for name, state, reason in (
            *collect_host_health(_probe, uid, home=home),
            *collect_package_config_health(_probe, uid),
            *collect_weekly_cleanup_health(_probe, uid),
            *collect_network_health(_probe, uid, config.web_interface_port if config is not None else 3773),
        ):
            record(name, state, reason)

    record("browser.playwright", "deferred", "Managed Playwright is not installed on CachyOS.", selected=False)
    for name, origin in (("desktop.accessibility", "user-session"),
                         ("desktop.portal", "portal")):
        record(name, "deferred", "Task-scoped automation requires basaltw desktop --native doctor/start from KDE and portal consent; this inventory does not start or verify it.",
               origin=origin)
    return {"schema_version": SCHEMA_VERSION, "observed_at": observed_at,
            "input_environment": input_environment,
            "capabilities": [record.to_dict() for record in records]}


def run_cachyos_doctor(args: argparse.Namespace) -> int:
    """Emit shareable metadata. Deferred prerequisites are not setup failures."""
    from lib.tool_results import failure, success, write_result

    try:
        report = collect_cachyos_doctor()
    except (OSError, KeyError, ValueError):
        error = "Could not resolve the invoking desktop account or diagnostic contract."
        if args.json:
            return write_result(failure("diagnostics_unavailable", error))
        print(f"Error: {error}")
        return 1
    if getattr(args, "attention", False):
        capabilities = report["capabilities"]
        counts = dict.fromkeys(("available", "deferred", "failed"), 0)
        for item in capabilities:
            counts[item["state"]] += 1
        report = {
            **report,
            "summary": {"total": len(capabilities), **counts},
            "capabilities": [item for item in capabilities if item["state"] != "available"],
        }
    if args.json:
        return write_result(success(**report))
    else:
        if "summary" in report:
            summary = report["summary"]
            print(f"{summary['total']} observations: {summary['available']} available (omitted), "
                  f"{summary['deferred']} deferred, {summary['failed']} failed")
        for item in report["capabilities"]:
            print(f"{item['name']}: {item['state']} — {item['reason']}")
        if report.get("input_environment") is not None:
            print("input_environment: " + json.dumps(report["input_environment"], ensure_ascii=True, sort_keys=True))
    return 0

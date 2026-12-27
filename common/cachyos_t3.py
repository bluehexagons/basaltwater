"""Stage CachyOS T3 runtimes before replacing the user's working service."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import contextmanager
import fcntl
import filecmp
import json
import os
from pathlib import Path
import re
import shutil
import stat
import tempfile
import time
from typing import Iterator
import urllib.error
import urllib.parse
import urllib.request
import uuid

from common.cachyos_steps import (
    T3_SERVICE, _MARKER, _directory, _home, _tool_path, _user_run, _user_unit_path, _write_managed,
)
from lib.atomic_io import read_json_file, write_json_atomic, write_text_atomic
from lib.config import SetupConfig
from lib.node_toolchain import SUPPORTED_NODE_RANGE, is_supported_node
from common import cachyos_aur as aur
from common import cachyos_t3_desktop as desktop
from lib.package_update_errors import (
    classify_upstream_tool_failure,
    format_deferred_update_warning,
    has_deferred_update,
    record_deferred_update,
)
from lib.remote_utils import CommandExecutionError, CommandTimeoutError, is_dry_run, run
from lib.t3code_runtime import is_t3_service_version, t3_native_probe_command
from lib.t3code_state import T3_STATE_RECOVERY, t3_v2_database
from lib.validation import validate_filesystem_path, validate_positive_integer


DESKTOP_PACKAGE = "t3code-bin"
COMPLETION_LOCK_FD_ENV = "BASALTW_CACHYOS_COMPLETION_LOCK_FD"
# Match upstream's preparation window for database migrations and optimization.
_T3_READINESS_TIMEOUT = 30 * 60
_T3_READINESS_PROGRESS_INTERVAL = 30
_T3_READINESS_STABLE_CHECKS = 3
# The standalone runtime's read-only migration check also requires a launcher protocol.
_T3_PREFLIGHT_PROTOCOL = 4
_T3_PREFLIGHT_TIMEOUT = 180


def _desktop_data_paths(home: Path) -> tuple[Path, Path, Path]:
    """Validate default desktop state without opening credential contents."""
    root = home / ".t3"
    userdata = root / "userdata"
    credentials = userdata / "clerk-tokens.json"
    validate_filesystem_path(str(credentials))
    for parent in home.parents:
        if parent.is_symlink():
            raise ValueError("Unsafe T3 desktop home ancestor")
    for path in (home, root, userdata, credentials):
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        directory = path != credentials
        if (info.st_uid != os.getuid() or
                not (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode))):
            raise ValueError("T3 desktop state must use owned directories and a regular credential file")
    return root, userdata, credentials


def _protect_desktop_data(home: Path) -> None:
    """Protect default desktop state, preserving its files and running app."""
    root, userdata, credentials = _desktop_data_paths(home)
    for path in (root, userdata, credentials):
        directory = path != credentials
        if directory:
            path.mkdir(mode=0o700, exist_ok=True)
        try:
            descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK |
                                 (os.O_DIRECTORY if directory else 0))
        except FileNotFoundError:
            if directory:
                raise
            continue  # Credential file is created only by the application.
        try:
            info = os.fstat(descriptor)
            if (info.st_uid != os.getuid() or
                    not (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode))):
                raise ValueError("Unsafe T3 desktop state ownership or type")
            os.fchmod(descriptor, 0o700 if directory else 0o600)
        finally:
            os.close(descriptor)


def _runtime_prefix(home: Path) -> Path:
    prefix = home / ".local/share/basaltwater/cachyos-t3"
    validate_filesystem_path(str(prefix))
    for path in (prefix, *prefix.parents):
        if path.is_symlink() or (path.exists() and not path.is_dir()):
            raise ValueError(f"Unsafe T3 directory: {path}")
    return prefix


def _check_managed_paths(home: Path) -> tuple[Path, Path]:
    unit = _user_unit_path(home)
    validate_filesystem_path(str(unit.parent))
    default_directory = home / ".config/systemd/user"
    if unit.parent != default_directory:
        for name in (T3_SERVICE, "t3code.service"):
            previous = default_directory / name
            if previous.exists() or previous.is_symlink():
                raise RuntimeError(
                    f"T3 user service remains at {previous}; resolve it using its original "
                    "configuration before changing XDG_CONFIG_HOME"
                )
    desktop.autostart_path(home)
    prefix = _runtime_prefix(home)
    marker = prefix / "desktop-mode"
    for path in (unit, marker):
        if path.is_symlink() or (path.exists() and (
            not path.is_file() or _MARKER not in path.read_text()
        )):
            raise ValueError(f"Refusing unmanaged T3 file: {path}")
    upstream = unit.with_name("t3code.service")
    if upstream.exists() or upstream.is_symlink():
        raise RuntimeError("An existing T3 user service is present; manage it with its original installer")
    dropins = unit.with_name(T3_SERVICE + ".d")
    if dropins.is_symlink() or (dropins.exists() and (
        not dropins.is_dir() or any(dropins.glob("*.conf"))
    )):
        raise RuntimeError("Unmanaged T3 service drop-ins are present; resolve them before switching or updating T3")
    _pending_completion(prefix)
    return prefix, unit


def _check_service_ownership(prefix: Path, unit: Path) -> None:
    """Inspect effective units, including global/runtime user-unit directories."""
    for name in ("t3code.service", T3_SERVICE):
        result = run([
            "systemctl", "--user", "show", name,
            "--property=LoadState", "--property=FragmentPath", "--property=DropInPaths",
            "--property=ActiveState",
        ], capture_output=True, check=False, timeout=15)
        values = dict(line.split("=", 1) for line in (result.stdout or "").splitlines() if "=" in line)
        if result.returncode or set(values) != {"LoadState", "FragmentPath", "DropInPaths", "ActiveState"}:
            raise RuntimeError("Cannot inspect T3 user service ownership; check the local systemd user session")
        if (values["LoadState"] == "not-found" and values["ActiveState"] == "inactive"
                and not values["FragmentPath"] and not values["DropInPaths"]):
            continue
        if name == "t3code.service":
            raise RuntimeError("An existing T3 user service is present; manage it with its original installer")
        if (values["LoadState"] != "loaded" or values["FragmentPath"] != str(unit)
                or values["DropInPaths"]):
            raise RuntimeError("Unmanaged or overridden Basaltwater T3 service; resolve it before switching or updating T3")
        if not unit.is_file():
            # A first-install rollback removes its new unit before reloading
            # systemd. If reload fails, systemd still reports the cached path.
            # Only an owned, incomplete fresh activation permits that absence.
            state = _activation_state(prefix / ".activation")
            if (values["ActiveState"] not in {"inactive", "failed"} or state is None
                    or state["had_unit"] or state["was_active"] or state["was_enabled"]):
                raise RuntimeError("Unmanaged or overridden Basaltwater T3 service; resolve it before switching or updating T3")


def preflight(config: SetupConfig) -> None:
    """Check T3 prerequisites before the setup runner installs any packages."""
    home = _home(config)
    prefix, unit = _check_managed_paths(home)
    if not config.t3code_desktop:
        t3_v2_database(prefix / "data", uid=os.getuid())
    _check_service_ownership(prefix, unit)
    if config.t3code_desktop:
        _desktop_data_paths(home)
        command = aur.install_command(home, DESKTOP_PACKAGE)
        if Path(command[0]).name == "shelly":
            aur.prepare_cache(home)


def desktop_package_issue(package_owner: Callable[[str], str | None]) -> str | None:
    """Check the two files used by the completion worker without launching T3."""
    from common.service_tools.cachyos_t3_refresh import APP_EXECUTABLE, APP_LAUNCHER

    for path in (APP_LAUNCHER, APP_EXECUTABLE):
        if not shutil.which(path):
            return f"{path} is missing or not executable. Repair {DESKTOP_PACKAGE} with your AUR helper."
        if package_owner(path) != DESKTOP_PACKAGE:
            return f"Could not verify {DESKTOP_PACKAGE} ownership of {path}. Inspect the package installation."
    return None


def _package_owner(path: str) -> str | None:
    owner = run(["pacman", "-Qqo", "--", path], capture_output=True, check=False, timeout=15)
    return owner.stdout.strip() if owner.returncode == 0 else None


def install_desktop(config: SetupConfig) -> None:
    """Install interactively, leaving disruptive mode changes for completion."""
    if config.dry_run or is_dry_run():
        print("  Would install/update T3 desktop through your AUR helper and stage desktop startup for setup completion")
        return
    home = _home(config)
    prefix, unit = _check_managed_paths(home)
    _check_service_ownership(prefix, unit)
    _desktop_data_paths(home)
    already_desktop = (prefix / "desktop-mode").is_file() and not unit.exists()
    version = aur.package_version(DESKTOP_PACKAGE)
    if version is None:
        command = aur.install_command(home, DESKTOP_PACKAGE)
        # Run as the desktop user with a terminal for sudo/build prompts. No
        # database refresh, full-system upgrade, or root AUR build is requested.
        aur.install_package(command, home, config=config)
        version = aur.package_version(DESKTOP_PACKAGE)
        if version is None:
            raise RuntimeError("AUR installation finished without t3code-bin")
    elif has_deferred_update(config, "system_packages"):
        print(f"  Keeping {DESKTOP_PACKAGE} {version}. AUR update check deferred until the full system upgrade succeeds.")
    else:
        update_deferred = False
        try:
            command = aur.update_command(home, DESKTOP_PACKAGE)
        except aur.AurUpdateQueryError as exc:
            if (
                already_desktop
                and exc.failure is not None
                and desktop_package_issue(_package_owner) is None
            ):
                record_deferred_update(
                    config,
                    scope="t3code_desktop",
                    step="Installing T3 Code desktop and staging startup for setup completion",
                    failure=exc.failure,
                )
                warning, guidance = format_deferred_update_warning(
                    exc.failure,
                    continuing_detail=f"Continuing setup with existing {DESKTOP_PACKAGE} {version}.",
                )
                print(warning, flush=True)
                print(guidance, flush=True)
                command = None
                update_deferred = True
            else:
                raise
        if command is not None:
            print(f"  Updating {DESKTOP_PACKAGE} through your AUR helper; complete its review prompts", flush=True)
            aur.install_package(command, home, config=config)
            updated = aur.package_version(DESKTOP_PACKAGE)
            if updated is None or updated == version:
                raise RuntimeError("AUR update did not change t3code-bin; finish the helper's review/install "
                                   "before rerunning setup. The update may have been cancelled.")
            version = updated
        elif not update_deferred:
            print("  No T3 desktop update reported by your AUR helper (including its ignore policy)")
    if issue := desktop_package_issue(_package_owner):
        raise RuntimeError(issue)
    _protect_desktop_data(home)
    _directory(prefix)
    with _setup_lock(prefix):
        _check_managed_paths(home)
        _check_service_ownership(prefix, unit)
        _activation_state(prefix / ".activation")
        desktop.enable_autostart(home)
        _stage_completion(config, prefix, {"mode": "desktop"})
    print(f"  T3 desktop: {DESKTOP_PACKAGE} {version}. Verified the packaged launcher and executable.")
    print("  Managed web service will be disabled after all setup steps finish; all T3 data retained")
    print("  Default ~/.t3 desktop state is private; existing credential contents retained")
    print("  T3 Code enabled at KDE login; normal quit stays stopped until the next login")
    print("  Setup completion starts or gracefully reloads the selected desktop when a graphical session is available")
    for tool in config.selected_agent_tools():
        if tool != "gh":
            binary = shutil.which("agy" if tool == "antigravity" else tool, path=_tool_path(home))
            if binary:
                print(f"  {tool} provider binary: {binary} (use in T3 provider settings if discovery fails)")


def _unit_quote(value: str) -> str:
    return json.dumps(value.replace("%", "%%"), ensure_ascii=False)


def _unit_exec_quote(value: str) -> str:
    # systemd expands $ even inside quoted ExecStart arguments.
    return _unit_quote(value.replace("$", "$$"))


def _unit_working_directory(value: str) -> str:
    """WorkingDirectory preserves literal paths; only percent specifiers expand."""
    validate_filesystem_path(value)
    if not os.path.isabs(value):
        raise ValueError("T3 working directory must be absolute")
    # Preserve trailing spaces and prevent a final backslash continuing the line.
    return value.replace("%", "%%").rstrip("/") + "/"


def _unit_exec_arg(value: str) -> str:
    if value.startswith("/"):
        return _unit_exec_quote(value)
    if re.fullmatch(r"[A-Za-z0-9_./:@+-]+", value):
        return value
    return _unit_exec_quote(value)


def _filtered_exec_start(binary: str, arguments: tuple[str, ...]) -> str:
    """Render T3's command through the shared credential-safe log filter."""

    filter_script = Path(__file__).resolve().parent / "service_tools/t3code_log_filter.py"
    validate_filesystem_path(str(filter_script), must_exist=True)
    command = (
        str(filter_script),
        "exec",
        binary,
        *arguments,
    )
    return "ExecStart=/usr/bin/python3 -I " + " ".join(
        _unit_exec_arg(value) for value in command
    )


@contextmanager
def _setup_lock(prefix: Path) -> Iterator[None]:
    descriptor = os.open(prefix / ".setup.lock", os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            raise ValueError("Unsafe T3 setup lock")
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("Another CachyOS T3 setup is running; retry after it finishes") from exc
        yield
    finally:
        os.close(descriptor)


def _check_binary(binary: Path, prefix: Path) -> None:
    if not binary.is_file() or not binary.resolve().is_relative_to(prefix.resolve()):
        raise ValueError(f"Refusing unsafe T3 runtime executable: {binary}")


def _check_runtime(prefix: Path, home: Path) -> str:
    binary = prefix / "bin/t3"
    _check_binary(binary, prefix)
    # The npm launcher downloads its executable into T3CODE_HOME even for
    # --version. Keep that download in this candidate, away from desktop state
    # and the working web runtime. --base-dir alone does not scope the launcher.
    result = _user_run(["env", f"T3CODE_HOME={prefix}", str(binary), "--version"], home,
                       capture_output=True, timeout=300)
    output = (result.stdout or result.stderr or "").strip()
    match = re.fullmatch(r"(?:t3 )?v?([0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?)", output)
    if not match or not is_t3_service_version(match.group(1)):
        raise RuntimeError("T3 runtime did not report a valid version")
    version = match.group(1)
    launcher = prefix / "lib/node_modules/t3/bin/t3.mjs"
    standalone = prefix / "runtime/versions" / version / "t3"
    if binary.resolve() == launcher or binary.resolve() == standalone:
        _check_binary(standalone, prefix)
        # The addon belongs to the archive's embedded Node, not host Node.
        command = t3_native_probe_command(str(standalone), None)
        if command is None:
            raise RuntimeError("T3 standalone runtime cannot be validated")
        _user_run(command, home, capture_output=True, timeout=15)
        if binary.resolve() == launcher:
            # Activate the validated archive directly. A relative link survives
            # candidate renaming and keeps subsequent CLI calls offline and
            # independent of the desktop's ~/.t3 runtime cache.
            binary.unlink()
            binary.symlink_to(os.path.relpath(standalone, binary.parent))
        return version
    # Version output alone does not load the native terminal addon. Older T3
    # releases place node-pty under t3, while newer releases bundle it under
    # the platform-specific CLI package. Exercise a disposable shell without
    # contacting providers or starting a T3 server.
    script = (
        "const root = process.argv[1];"
        "const paths = [root];"
        "try {"
        "  const platformPackage = '@t3code/t3-' + process.platform + '-' + process.arch;"
        "  const packageJson = require.resolve(platformPackage + '/package.json', {paths: [root]});"
        "  paths.push(require('node:path').dirname(packageJson));"
        "} catch {}"
        "const pty = require(require.resolve('node-pty', {paths}));"
        "const child = pty.spawn('/bin/sh', ['-c', 'exit 0'], {cwd: '/', env: {PATH: '/usr/bin:/bin'}});"
        "const timer = setTimeout(() => {child.kill(); process.exit(1)}, 5000);"
        "child.onExit(({exitCode}) => {clearTimeout(timer); process.exit(exitCode === 0 ? 0 : 1)});"
    )
    _user_run(["node", "-e", script, str(prefix / "lib/node_modules/t3")], home,
              capture_output=True, timeout=15)
    return version


def _web_database_issue(binary: Path, prefix: Path, home: Path) -> str | None:
    """Check an existing isolated V2 database with the runtime that would open it."""
    try:
        database = t3_v2_database(prefix / "data", uid=os.getuid())
    except RuntimeError as exc:
        return str(exc)
    if database is None:
        return None
    unavailable = f"T3 could not confirm compatibility with the existing web database. {T3_STATE_RECOVERY}"
    try:
        result = _user_run([
            str(binary), "__service-preflight", "--database-path", str(database),
            "--launcher-protocol", str(_T3_PREFLIGHT_PROTOCOL),
        ], home, capture_output=True, check=False, timeout=_T3_PREFLIGHT_TIMEOUT)
        payload = json.loads(result.stdout) if result.returncode == 0 and result.stdout else None
    except (OSError, ValueError):
        return unavailable
    if not isinstance(payload, dict) or not is_t3_service_version(payload.get("version")):
        return unavailable
    if payload.get("status") == "blocked":
        # Upstream diagnostics can include database contents. Keep them private.
        return f"T3 preflight refused the existing web database. {T3_STATE_RECOVERY}"
    protocol = payload.get("launcherProtocol")
    if payload.get("status") == "ready" and type(protocol) is int and protocol == _T3_PREFLIGHT_PROTOCOL:
        return None
    return unavailable


def _check_web_database(candidate: Path, prefix: Path, home: Path) -> None:
    issue = _web_database_issue(candidate / "bin/t3", prefix, home)
    if issue:
        raise RuntimeError(issue)


def _wait_for_ui(url: str) -> None:
    """Allow migrations to finish and require one stable service invocation."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    expected = urllib.parse.urlsplit(url)

    def same_origin(location: str) -> bool:
        try:
            observed = urllib.parse.urlsplit(location)
            return (
                observed.scheme == expected.scheme
                and observed.hostname == expected.hostname
                and observed.port == expected.port
            )
        except ValueError:
            return False

    stable = 0
    stable_invocation = None
    started = time.monotonic()
    deadline = started + _T3_READINESS_TIMEOUT
    next_progress = started + _T3_READINESS_PROGRESS_INTERVAL
    failure = f"within {_T3_READINESS_TIMEOUT} seconds"
    while time.monotonic() < deadline:
        active = run(["systemctl", "--user", "is-active", "--quiet", T3_SERVICE],
                     check=False, timeout=15)
        if active.returncode == 0:
            try:
                with opener.open(url, timeout=2) as response:
                    if response.status == 200 and same_origin(response.geturl()):
                        invocation = run([
                            "systemctl", "--user", "show", T3_SERVICE,
                            "--property=InvocationID,ActiveState",
                        ], check=False, capture_output=True, timeout=15)
                        properties = dict(line.split("=", 1) for line in (invocation.stdout or "").splitlines()
                                          if "=" in line)
                        current = properties.get("InvocationID", "").lower()
                        if (invocation.returncode == 0 and properties.get("ActiveState") == "active"
                                and re.fullmatch(r"[0-9a-f]{32}", current)):
                            stable = stable + 1 if current == stable_invocation else 1
                            stable_invocation = current
                            if stable >= _T3_READINESS_STABLE_CHECKS and time.monotonic() < deadline:
                                print(f"  T3 HTTP UI reachable: {url}")
                                print("  Provider threads and interactive terminals still require a client test")
                                return
                        else:
                            stable = 0
                    else:
                        stable = 0
            except (OSError, urllib.error.URLError):
                stable = 0
        else:
            stable = 0
            failed = run(["systemctl", "--user", "is-failed", "--quiet", T3_SERVICE],
                         check=False, timeout=15)
            if failed.returncode == 0:
                failure = "because systemd reports a failed service"
                break
        now = time.monotonic()
        if now >= next_progress:
            print(f"  Waiting for T3 Code startup ({int(now - started)}s; "
                  "database migration may take several minutes)", flush=True)
            next_progress = now + _T3_READINESS_PROGRESS_INTERVAL
        if now < deadline:
            time.sleep(min(1, deadline - now))
    raise RuntimeError(f"T3 UI did not become reachable {failure}; "
                       f"inspect journalctl --user -u {T3_SERVICE}")


def _prune_releases(releases: Path, keep: set[Path]) -> None:
    """Retain the current and previous runtime; never adopt unmarked directories."""
    for entry in releases.iterdir():
        marker = entry / ".basaltwater-release"
        if entry in keep or entry.is_symlink() or not entry.is_dir():
            continue
        try:
            if marker.is_symlink() or not marker.is_file() or marker.read_text() != _MARKER:
                continue
            shutil.rmtree(entry)
        except (OSError, UnicodeError):
            print("  WARNING: An older T3 runtime could not be pruned; current and previous releases retained")


def install(config: SetupConfig) -> None:
    if config.dry_run or is_dry_run():
        print("  Would stage/update the T3 web service and remove managed desktop login startup after activation")
        return
    home = _home(config)
    prefix, unit = _check_managed_paths(home)
    t3_v2_database(prefix / "data", uid=os.getuid())
    _check_service_ownership(prefix, unit)
    version = _user_run(["node", "--version"], home, capture_output=True, timeout=30).stdout.strip()
    if not is_supported_node(version):
        raise RuntimeError(f"T3 requires managed Node {SUPPORTED_NODE_RANGE}; update your Node runtime and rerun")

    _directory(unit.parent)
    _directory(prefix)
    with _setup_lock(prefix):
        _check_managed_paths(home)
        _check_service_ownership(prefix, unit)
        _activation_state(prefix / ".activation")
        _install_locked(config, home, prefix, unit)


def _pending_completion(prefix: Path) -> dict | None:
    path = prefix / "pending-completion.json"
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or info.st_mode & 0o077 or info.st_nlink != 1):
        raise ValueError("Unsafe T3 pending completion record")
    record = read_json_file(str(path), max_bytes=32768)
    if (not isinstance(record, dict) or record.get("owner") != _MARKER
            or record.get("mode") not in ("web", "desktop")
            or not isinstance(record.get("request"), str)
            or not re.fullmatch(r"[0-9a-f]{32}", record["request"])):
        raise ValueError("Invalid T3 pending completion record")
    expected = {"owner", "request", "mode"}
    if record["mode"] == "web":
        expected |= {"candidate", "content", "url"}
    if set(record) != expected or not all(isinstance(value, str) for value in record.values()):
        raise ValueError("Invalid T3 pending completion record")
    return record


def collect_completion_health(home: Path) -> tuple[str, str] | None:
    """Expose unfinished activation independently of the currently running app."""
    try:
        pending = _pending_completion(_runtime_prefix(home))
    except FileNotFoundError:
        return None  # The worker can retire the record during observation.
    except (OSError, ValueError):
        return "failed", "T3 completion record is unsafe or unreadable. Inspect it locally before retrying."
    if pending is None:
        return None
    return ("deferred", f"T3 {pending['mode']} activation is still pending. "
            "Check the setup completion journal for a queued, failed, or interrupted worker.")


def _stage_completion(config: SetupConfig, prefix: Path, values: dict) -> None:
    _pending_completion(prefix)  # Preserve an unsafe or unmanaged destination.
    request = uuid.uuid4().hex
    record = {"owner": _MARKER, "request": request, **values}
    if len((json.dumps(record, indent=2) + "\n").encode("utf-8")) > 32768:
        raise ValueError("T3 completion configuration exceeds its record limit")
    write_json_atomic(str(prefix / "pending-completion.json"), record)
    config._cachyos_t3_completion_request = request


def finalize_setup(config: SetupConfig) -> None:
    """Queue disruptive T3 work only after steps, saved state and notifications."""
    if config.web_interfaces and has_deferred_update(config, "t3code_web"):
        print("  T3 web update was deferred; keeping existing managed T3 web service unchanged")
        return
    if config.t3code_desktop or config.web_interfaces:
        desktop.queue_refresh(config)


@contextmanager
def setup_completion_lock(config: SetupConfig) -> Iterator[int | None]:
    """Keep queued workers outside the whole interactive setup/refresh run."""
    if config.dry_run or is_dry_run():
        yield None
        return
    if os.getuid() == 0:
        raise RuntimeError("Run CachyOS setup as the desktop user, without sudo")
    runtime = Path(f"/run/user/{os.getuid()}")
    info = runtime.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise RuntimeError("T3 completion requires an owned private user runtime directory")
    descriptor = os.open(runtime / "basaltwater-t3-desktop-refresh.lock",
                         os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        info = os.fstat(descriptor)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_nlink != 1 or info.st_mode & 0o077):
            raise RuntimeError("Unsafe T3 completion lock")
        inherited_value = os.environ.pop(COMPLETION_LOCK_FD_ENV, None)
        if inherited_value is not None:
            inherited = validate_positive_integer(inherited_value, "completion lock descriptor")
            if inherited <= 2:
                raise ValueError("Invalid T3 completion lock descriptor")
            inherited_info = os.fstat(inherited)
            if (inherited_info.st_dev, inherited_info.st_ino) != (info.st_dev, info.st_ino):
                raise ValueError("Inherited T3 completion lock does not match its private runtime file")
            os.close(descriptor)
            descriptor = inherited
            os.set_inheritable(descriptor, False)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RuntimeError("Another CachyOS setup or T3 completion is running; retry after it finishes") from error
        yield descriptor
    finally:
        os.close(descriptor)


def complete_setup(
    home: Path, mode: str, request: str, *,
    restart_desktop: Callable[[Callable[[], None]], object] | None = None,
) -> bool:
    """Activate the matching request. The desktop handler calls finish just before exec."""
    prefix, unit = _check_managed_paths(home)
    _check_service_ownership(prefix, unit)
    with _setup_lock(prefix):
        record = _pending_completion(prefix)
        if record is None or record["request"] != request or record["mode"] != mode:
            print("T3 completion superseded; no service or desktop was changed", flush=True)
            return False
        pending_path = prefix / "pending-completion.json"
        if mode == "desktop":
            if restart_desktop is None:
                raise ValueError("T3 desktop completion requires a relaunch handler")
            _recover_activation(prefix, unit, home=home, start_previous=False)
            if unit.exists():
                run(["systemctl", "--user", "disable", "--now", T3_SERVICE])
                active = run(["systemctl", "--user", "is-active", T3_SERVICE], capture_output=True, check=False)
                if active.returncode != 3 or active.stdout.strip() not in {"inactive", "failed"}:
                    raise RuntimeError("Could not verify that the managed T3 web service stopped; inspect systemctl --user")
                enabled = run(["systemctl", "--user", "is-enabled", T3_SERVICE], capture_output=True, check=False)
                if enabled.returncode != 1 or enabled.stdout.strip() != "disabled":
                    raise RuntimeError("Managed T3 web service remains enabled; inspect user/global systemd enablement")
            _write_managed(prefix / "desktop-mode", _MARKER + "\n", mode=0o600)
            # A successful exec never returns. Keep the record through shutdown
            # and restore it if exec fails synchronously after removing it.
            try:
                restart_desktop(pending_path.unlink)
            except BaseException:
                if not pending_path.exists():
                    write_json_atomic(str(pending_path), record)
                raise
            pending_path.unlink(missing_ok=True)
        else:
            candidate = Path(record["candidate"])
            validate_filesystem_path(str(candidate), must_exist=True)
            if (candidate.parent != prefix / "releases" or candidate.is_symlink()
                    or (candidate / ".basaltwater-release").read_text() != _MARKER
                    or not record["content"].startswith(_MARKER + "\n")):
                raise ValueError("Unsafe staged T3 web runtime")
            _check_binary(candidate / "bin/t3", candidate)
            _check_web_database(candidate, prefix, home)
            _recover_activation(prefix, unit, home=home)
            previous = (prefix / "bin/t3").resolve()
            _activate(prefix, unit, candidate, record["content"], record["url"], home=home)
            desktop.disable_autostart(home)
            (prefix / "desktop-mode").unlink(missing_ok=True)
            keep = {candidate}
            releases = prefix / "releases"
            if previous.is_relative_to(releases):
                keep.add(releases / previous.relative_to(releases).parts[0])
            _prune_releases(releases, keep)
            pending_path.unlink()
    return True


def _copy_entry(source: Path, destination: Path) -> None:
    with tempfile.TemporaryDirectory(prefix=".t3-copy-", dir=destination.parent) as temporary:
        entry = Path(temporary) / "entry"
        shutil.copy2(source, entry, follow_symlinks=False)
        if not entry.is_symlink():
            with entry.open("rb") as stream:
                os.fsync(stream.fileno())
        os.replace(entry, destination)


def _same_entry(left: Path, right: Path) -> bool:
    if left.is_symlink() or right.is_symlink():
        return left.is_symlink() and right.is_symlink() and os.readlink(left) == os.readlink(right)
    return left.is_file() and right.is_file() and filecmp.cmp(left, right, shallow=False)


def _activation_state(transaction: Path) -> dict[str, bool | int] | None:
    """Read an owned activation record without changing files or systemd state."""
    if not transaction.exists() and not transaction.is_symlink():
        return None
    if transaction.is_symlink() or not transaction.is_dir():
        raise ValueError("Unmanaged T3 .activation directory; inspect it before retrying")
    owner = transaction / "owner"
    if owner.is_symlink() or not owner.is_file() or owner.read_text() != _MARKER:
        raise ValueError("Unmanaged T3 .activation directory; inspect it before retrying")
    if (transaction / "committed").is_file() or not (transaction / "state.json").exists():
        # No activation began, or it passed its UI check before interruption.
        return None
    state = read_json_file(str(transaction / "state.json"), max_bytes=1024)
    if (not isinstance(state, dict)
            or set(state) != {"had_binary", "had_unit", "was_active", "was_enabled", "unit_mode"}
            or any(type(state[key]) is not bool for key in ("had_binary", "had_unit", "was_active", "was_enabled"))
            or type(state["unit_mode"]) is not int or not 0 <= state["unit_mode"] <= 0o777):
        raise ValueError("Invalid T3 recovery record; inspect the private .activation directory")
    proposed = transaction / T3_SERVICE
    if proposed.is_symlink() or not proposed.is_file() or _MARKER not in proposed.read_text():
        raise ValueError("Invalid T3 recovery unit; inspect the private .activation directory")
    return state


def _recover_activation(prefix: Path, unit: Path, *, home: Path, start_previous: bool = True) -> None:
    transaction = prefix / ".activation"
    state = _activation_state(transaction)
    if not transaction.exists():
        return
    _directory(transaction)
    if state is None:
        shutil.rmtree(transaction)
        return
    proposed = transaction / T3_SERVICE
    previous = transaction / "previous-unit"
    previous_content = previous.read_text() if state["had_unit"] else ""
    allowed_units = [proposed.read_text()]
    if state["had_unit"]:
        allowed_units.append(previous_content)
    unit_present = unit.exists() or unit.is_symlink()
    if state["had_unit"] and not unit_present:
        raise ValueError("T3 unit was removed outside setup; preserve and inspect .activation before retrying")
    if unit.is_symlink() or (unit_present and unit.read_text() not in allowed_units):
        raise ValueError("T3 unit changed outside setup; preserve and inspect .activation before retrying")
    binary = prefix / "bin/t3"
    _directory(binary.parent)
    binary_present = binary.exists() or binary.is_symlink()
    if state["had_binary"] and not binary_present:
        raise ValueError("T3 executable was removed outside setup; inspect .activation before retrying")
    allowed_binaries = ("previous-t3", "next-t3") if state["had_binary"] else ("next-t3",)
    if binary_present and not any(
        _same_entry(binary, transaction / name) for name in allowed_binaries
    ):
        raise ValueError("T3 executable changed outside setup; inspect .activation before retrying")
    stopped = run(["systemctl", "--user", "stop", T3_SERVICE], check=False)
    if stopped.returncode not in (0, 5):
        raise RuntimeError("Cannot stop T3 for recovery; runtime snapshots retained in .activation")
    issue = None
    previous_binary = transaction / "previous-t3"
    resume_previous = bool(previous_content and (state["was_enabled"] or (state["was_active"] and start_previous)))
    if resume_previous and "--base-dir" not in previous_content:
        issue = f"The previous T3 web service predates isolated data. {T3_STATE_RECOVERY}"
    elif resume_previous:
        # Snapshot links are relative to the live CLI directory. Confirm that
        # this is also the executable used by the saved service unit.
        runtime = None
        if previous_binary.is_symlink():
            runtime = Path(os.path.normpath(binary.parent / os.readlink(previous_binary)))
        data_argument = f" --base-dir {_unit_exec_arg(str(prefix / 'data'))} "
        if runtime is not None and any(
            line.startswith("ExecStart=")
            and f"{_unit_exec_arg(str(runtime))} serve " in line
            and data_argument in line
            for line in previous_content.splitlines()
        ):
            _check_binary(runtime, prefix)
            issue = _web_database_issue(runtime, prefix, home)
        else:
            issue = f"T3 could not verify the previous web runtime and data directory. {T3_STATE_RECOVERY}"
    if (issue or not state["was_enabled"]) and unit.exists():
        run(["systemctl", "--user", "disable", T3_SERVICE])
        if issue:
            enabled = run(["systemctl", "--user", "is-enabled", T3_SERVICE], capture_output=True, check=False)
            if enabled.returncode != 1 or enabled.stdout.strip() != "disabled":
                raise RuntimeError("Cannot verify that T3 is disabled for recovery. Runtime snapshots retained in .activation")
    if state["had_binary"]:
        _copy_entry(previous_binary, binary)
    else:
        binary.unlink(missing_ok=True)
    if state["had_unit"]:
        write_text_atomic(str(unit), previous_content, mode=state["unit_mode"])
    else:
        unit.unlink(missing_ok=True)
    run(["systemctl", "--user", "daemon-reload"])
    if not issue:
        if state["was_enabled"] and start_previous:
            run(["systemctl", "--user", "enable", T3_SERVICE])
        if state["was_active"] and start_previous:
            run(["systemctl", "--user", "start", T3_SERVICE])
    shutil.rmtree(transaction)
    if issue:
        print(f"  {issue.rstrip('.')}. Restored the previous T3 runtime and unit with the service disabled. "
              "Use a compatible T3 release to resume web service.", flush=True)
    else:
        print("  Restored the previous T3 runtime and unit. Application data was not rolled back.")


def _activate(prefix: Path, unit: Path, candidate: Path, content: str, url: str, *, home: Path) -> None:
    binary = prefix / "bin/t3"
    transaction = prefix / ".activation"
    transaction.mkdir(mode=0o700)
    write_text_atomic(str(transaction / "owner"), _MARKER)
    proposed = transaction / T3_SERVICE
    proposed.write_text(content)
    try:
        run(["systemd-analyze", "--user", "verify", str(proposed)], capture_output=True, timeout=30)
        had_binary = binary.exists() or binary.is_symlink()
        had_unit = unit.exists()
        if had_binary:
            _copy_entry(binary, transaction / "previous-t3")
        if had_unit:
            write_text_atomic(str(transaction / "previous-unit"), unit.read_text())
        was_active = run(["systemctl", "--user", "is-active", "--quiet", T3_SERVICE], check=False).returncode == 0
        was_enabled = run(["systemctl", "--user", "is-enabled", "--quiet", T3_SERVICE], check=False).returncode == 0
        write_json_atomic(str(transaction / "state.json"), {
            "had_binary": had_binary, "had_unit": had_unit,
            "was_active": was_active, "was_enabled": was_enabled,
            "unit_mode": stat.S_IMODE(unit.stat().st_mode) if had_unit else 0o644,
        })
        if had_unit or was_active:
            run(["systemctl", "--user", "stop", T3_SERVICE])
        # The outgoing service may have written migrations after staging or
        # after the completion worker's first check.
        _check_web_database(candidate, prefix, home)
        link = transaction / "next-t3"
        link.symlink_to(os.path.relpath(candidate / "bin/t3", binary.parent))
        _copy_entry(link, binary)
        _write_managed(unit, content)
        run(["systemctl", "--user", "daemon-reload"])
        run(["systemctl", "--user", "enable", T3_SERVICE])
        run(["systemctl", "--user", "start", T3_SERVICE])
        _wait_for_ui(url)
        write_text_atomic(str(transaction / "committed"), "UI check passed\n")
    except BaseException:
        try:
            _recover_activation(prefix, unit, home=home)
        except Exception as exc:
            raise RuntimeError("T3 recovery is incomplete; snapshots and runtimes retained in "
                               f"{transaction}. Resolve the service error and rerun setup to retry recovery.") from exc
        raise
    shutil.rmtree(transaction)


def _install_locked(config: SetupConfig, home: Path, prefix: Path, unit: Path) -> None:
    data = prefix / "data"
    t3_v2_database(data, uid=os.getuid())
    binary = prefix / "bin/t3"
    releases = prefix / "releases"
    _directory(binary.parent)
    _directory(releases)
    had_binary = binary.exists() or binary.is_symlink()
    if had_binary:
        _check_binary(binary, prefix)
    already_web = had_binary and unit.is_file() and not (prefix / "desktop-mode").exists()
    candidate = Path(tempfile.mkdtemp(prefix="candidate-", dir=releases))
    staged = False
    try:
        # npm never writes into the active prefix, even when the package version
        # is unchanged. Native dependencies may need rebuilding after a Node update.
        try:
            _user_run(["npm", "install", "--global", "--prefix", str(candidate),
                       "--allow-scripts=node-pty,msgpackr-extract", "t3@latest"], home, tee_output=True)
        except (CommandExecutionError, CommandTimeoutError) as exc:
            timed_out = isinstance(exc, CommandTimeoutError)
            output = exc.stderr or ""
            if isinstance(exc, CommandExecutionError) and exc.result is not None:
                output = "\n".join(part for part in (exc.result.stderr, exc.result.stdout) if part) or output
            failure = classify_upstream_tool_failure(
                "tool",
                "T3 Code web runtime",
                output,
                None if timed_out else exc.returncode,
                timed_out=timed_out,
            )
            if already_web and failure is not None:
                record_deferred_update(
                    config,
                    scope="t3code_web",
                    step="Installing or updating CachyOS T3 Code user service",
                    failure=failure,
                )
                warning, guidance = format_deferred_update_warning(
                    failure,
                    continuing_detail="Keeping existing managed T3 Code web service and continuing setup.",
                )
                print(warning, flush=True)
                print(guidance, flush=True)
                return
            raise
        version = _check_runtime(candidate, home)
        (candidate / ".basaltwater-release").write_text(_MARKER)
        release = releases / f"{version}-{candidate.name.removeprefix('candidate-')}"
        candidate.rename(release)
        candidate = release
        _check_runtime(candidate, home)
        workspace = config.agent_workspace or str(home / "repos")
        _directory(Path(workspace))
        validate_filesystem_path(workspace, must_exist=True, check_writable=True)
        host = config.web_interface_host or "127.0.0.1"
        _directory(data)
        _check_web_database(candidate, prefix, home)
        service_arguments = (
            "serve",
            "--host",
            host,
            "--port",
            str(config.web_interface_port),
            "--base-dir",
            str(data),
            "--no-browser",
        )
        if unit.exists() and "--base-dir" not in unit.read_text():
            print("  Moving the managed web service to isolated data; previous ~/.t3 data is retained, not migrated")
        content = (
            f"{_MARKER}\n[Unit]\nDescription=Local CachyOS T3 Code\n"
            "\n[Service]\nType=simple\nUMask=0077\n"
            # Match upstream 0.1.6's server priorities relative to its agent
            # slices. MemoryLow is effective only when ancestors grant it.
            "CPUWeight=1000\nIOWeight=1000\nMemoryLow=1536M\n"
            "OOMScoreAdjust=100\nManagedOOMPreference=avoid\n"
            # An OOM-killed helper must not stop every session in this unit.
            "OOMPolicy=continue\n"
            f"WorkingDirectory={_unit_working_directory(workspace)}\n"
            f"Environment={_unit_quote('PATH=' + _tool_path(home))}\n"
            "UnsetEnvironment=T3CODE_STATE_DIR T3CODE_BASE_DIR T3CODE_HOME\n"
            f"{_filtered_exec_start(str(candidate / 'bin/t3'), service_arguments)}\n"
            # The foreground CLI exits 130 after an orderly interrupt or stop.
            "SuccessExitStatus=130\n"
            "Restart=on-failure\nRestartSec=5\n\n[Install]\nWantedBy=default.target\n"
        )
        # Validate without replacing the effective unit or stopping its terminal
        # children. The independent completion worker owns activation/readiness.
        with tempfile.TemporaryDirectory(prefix=".verify-", dir=prefix) as temporary:
            proposed = Path(temporary) / T3_SERVICE
            proposed.write_text(content)
            run(["systemd-analyze", "--user", "verify", str(proposed)], capture_output=True, timeout=30)
        _stage_completion(config, prefix, {"mode": "web", "candidate": str(candidate),
                                         "content": content,
                                         "url": f"http://{host}:{config.web_interface_port}/"})
        staged = True
        print("  T3 web runtime validated and staged; activation/readiness follow all setup steps")
    finally:
        if not staged and not (prefix / ".activation").exists():
            shutil.rmtree(candidate)

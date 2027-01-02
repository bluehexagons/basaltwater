"""T3 Code server and web-interface setup steps."""

from __future__ import annotations

import fcntl
import hashlib
import ipaddress
import json
import os
import pwd
import re
import shlex
import shutil
import stat
import subprocess
import tempfile
import time
import urllib.error
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Iterator

from common.agent_steps import (
    _tool_path,
    agent_workflow_skill_names,
    install_managed_agent_skills,
)
from common.common_steps import _run_as_login_user
from lib.agent.probe import run_probe
from lib.agent.skill_bundles import BROWSER_AGENT_SKILL_NAMES, T3_CAPABILITY_AGENT_SKILL_NAMES
from lib.atomic_io import (
    read_json_file,
    remove_file_durable,
    write_bytes_atomic,
    write_json_atomic,
    write_text_atomic,
)
from lib.auth_failure_bans import (
    configure_nginx_auth_failure_ban,
    remove_nginx_auth_failure_ban,
)
from lib.cleanup_paths import process_uses_path, remove_checked_path
from lib.command_results import command_error
from lib.config import SetupConfig
from lib.local_http import open_loopback
from lib.machine_state import can_manage_system_services
from lib.node_toolchain import SUPPORTED_NODE_RANGE, is_supported_node
from lib.remote_utils import get_user_home, install_package, is_dry_run, missing_packages, run
from lib.setup_directories import directory_fd
from lib.ufw_ingress import verify_live_ufw_ingress
from lib.t3code_runtime import (
    T3_MINIMUM_ACTIVE_SERVICE_PROTOCOL,
    T3_VERSION_EXECUTABLES,
    T3_VERSION_PATTERN,
    has_t3_active_runtime_contract,
    inspect_t3_service_environment,
    is_known_t3_service_protocol,
    is_t3_stable_service_version,
    is_t3_service_version,
    is_t3_standalone_binary,
    t3_native_probe_command,
    t3_service_environment_probe_command,
    t3_version_binary,
    t3_version_root,
)
from lib.t3code_state import T3_STATE_RECOVERY, T3_USER_UNIT_RELATIVE, managed_debian_t3_base, t3_v2_database
from lib.validation import (
    validate_filesystem_path,
    validate_network_ip_or_cidr,
    validate_t3_bind_host,
)
from lib.validators import validate_username


T3_SERVICE_NAME = "t3code"
LEGACY_T3_SERVICE_NAME = "basaltwater-t3code"
LEGACY_T3_SERVICE_FILE = f"/etc/systemd/system/{LEGACY_T3_SERVICE_NAME}.service"
T3_CONNECT_RESTART_PATH_UNIT = "basaltwater-t3code-connect.path"
T3_CONNECT_RESTART_SERVICE_UNIT = "basaltwater-t3code-connect.service"
T3_CONNECT_RESTART_PATH_FILE = (
    f"/etc/systemd/system/{T3_CONNECT_RESTART_PATH_UNIT}"
)
T3_CONNECT_RESTART_SERVICE_FILE = (
    f"/etc/systemd/system/{T3_CONNECT_RESTART_SERVICE_UNIT}"
)
T3_UFW_RULE_COMMENT_PREFIX = "basaltwater T3 Code"
DEVICE_PAIRING_SERVICE_NAME = "basaltwater-device-pairing"
DEVICE_PAIRING_SERVICE_FILE = (
    f"/etc/systemd/system/{DEVICE_PAIRING_SERVICE_NAME}.service"
)
DEVICE_PAIRING_CONFIG_DIR = "/etc/basaltwater/device-pairing"
DEVICE_PAIRING_AUTH_FILE = f"{DEVICE_PAIRING_CONFIG_DIR}/htpasswd"
DEVICE_PAIRING_PROVIDERS_FILE = f"{DEVICE_PAIRING_CONFIG_DIR}/providers.json"
DEVICE_PAIRING_PAYLOAD_FILE = "/opt/basaltwater/device_pairing_payload/htpasswd"
DEVICE_PAIRING_SOCKET = "/run/basaltwater-device-pairing/http.sock"
DEVICE_PAIRING_SCRIPT = (
    "/opt/basaltwater/common/service_tools/device_pairing_service.py"
)
DEVICE_PAIRING_SOURCE = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "service_tools", "device_pairing_service.py"
)
DEVICE_PAIRING_TEMPLATES_SOURCE = os.path.join(
    os.path.dirname(DEVICE_PAIRING_SOURCE), "web_panel_templates.py"
)
T3_ADMIN_PAIR_SCRIPT = (
    "/opt/basaltwater/common/service_tools/t3code_admin_pair.py"
)
T3_SERVICE_LOG_FILTER_SCRIPT = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    "service_tools",
    "t3code_log_filter.py",
)
T3_AGENT_SKILLS_ROOT = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "agent_skills"
)
DEVICE_PAIRING_NGINX_SITE = "/etc/nginx/sites-available/basaltwater-device-pairing"
DEVICE_PAIRING_NGINX_LINK = "/etc/nginx/sites-enabled/basaltwater-device-pairing"
DEVICE_PAIRING_AUTH_FAILURE_LOG = (
    "/var/log/nginx/basaltwater-device-pairing-auth-failures.log"
)
_UFW_NUMBERED_RULE_RE = re.compile(r"^\[\s*(\d+)\]\s+(.*)$")
_T3_RUNTIME_RELATIVE_PATH = (".t3", "runtime")
# Setup installed T3 from npm here until T3 began managing its own runtime.
_LEGACY_T3_NPM_RUNTIME = (".local", "share", "basaltwater", "t3code")
_LEGACY_T3_NPM_FILES = {"node_modules", "package.json", "package-lock.json"}
_T3_GH_CONFIG_EXPORT = 'export GH_CONFIG_DIR="$HOME/.config/gh"'
_T3_NATIVE_PACKAGES = ("node-pty", "msgpackr-extract")
_T3_NPX_INNER_ENV = (
    "/usr/bin/env",
    "-u", "npm_config_allow_scripts",
    "-u", "NPM_CONFIG_ALLOW_SCRIPTS",
    "-u", "npm_config_dangerously_allow_all_scripts",
    "-u", "NPM_CONFIG_DANGEROUSLY_ALLOW_ALL_SCRIPTS",
)
_T3_INSTALL_LAUNCHER_PROTOCOL = 4
_T3_INSTALL_PREFLIGHT_TIMEOUT = 180
# Match the upstream launcher's preparation window: database imports,
# migrations and SQLite optimization can take minutes on existing histories.
_T3_READINESS_TIMEOUT = 30 * 60
_T3_READINESS_PROGRESS_INTERVAL = 30
_T3_READINESS_STABLE_CHECKS = 3
_T3_COMMAND_OUTPUT_EXCERPT_LIMIT = 1200
_T3_NATIVE_PROBE_TIMEOUT = 30
_T3_NATIVE_REBUILD_TIMEOUT = 10 * 60
_T3_TUNNEL_HANDOFF_MIN_VERSION = (0, 1, 12)


def _workspace(config: SetupConfig, home: str) -> str:
    path = config.agent_workspace or os.path.join(home, "repos")
    validate_filesystem_path(path, must_exist=False)
    return path


def _is_loopback(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _ufw_numbered_rules() -> list[tuple[int, str, str]]:
    """Return numbered UFW rules as ``(number, comment, line)`` records."""

    result = run("ufw status numbered", check=False, capture_output=True)
    if result.returncode != 0 or not isinstance(result.stdout, str):
        raise RuntimeError("Could not inspect UFW rules for T3 Code")
    rules: list[tuple[int, str, str]] = []
    for line in result.stdout.splitlines():
        match = _UFW_NUMBERED_RULE_RE.match(line.strip())
        if not match:
            continue
        comment = line.split("#", 1)[1].strip() if "#" in line else ""
        rules.append((int(match.group(1)), comment, line))
    return rules


def _remove_managed_rules(
    rules: list[tuple[int, str, str]],
    desired_comments: set[str],
) -> None:
    stale_numbers = [
        number
        for number, comment, _line in rules
        if comment.startswith(T3_UFW_RULE_COMMENT_PREFIX)
        and comment not in desired_comments
    ]
    for number in sorted(stale_numbers, reverse=True):
        result = run(
            f"ufw --force delete {number}",
            check=False,
            capture_output=True,
        )
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip()
            raise RuntimeError(
                "Could not remove a stale T3 Code firewall rule"
                + (f": {detail}" if detail else "")
            )


def _configure_firewall(config: SetupConfig, port: int, host: str) -> None:
    sources = [
        validate_network_ip_or_cidr(source, "T3 Code web source")
        for source in config.effective_web_interface_sources()
    ]

    active = run(
        "ufw status 2>/dev/null | grep -q 'Status: active'",
        check=False,
    ).returncode == 0
    if _is_loopback(host):
        if active:
            _remove_managed_rules(_ufw_numbered_rules(), set())
        return
    if not sources:
        raise RuntimeError(
            "A non-loopback T3 Code web bind requires --access-source or "
            "--web-interface-source or --web-interface-lan"
        )
    if not active:
        raise RuntimeError(
            "T3 Code web access outside loopback requires an active UFW firewall"
        )

    existing_rules = _ufw_numbered_rules()
    existing_managed_comments = {
        comment
        for _number, comment, _line in existing_rules
        if comment.startswith(T3_UFW_RULE_COMMENT_PREFIX)
    }
    exposed_ports = [(port, "")]
    if config.device_pairing_providers:
        exposed_ports.append((config.device_pairing_port, " pairing"))
    conflicting = []
    for exposed_port, _suffix in exposed_ports:
        conflicting.extend(
            line
            for _number, comment, line in existing_rules
            if f"{exposed_port}/tcp" in line
            and "ALLOW IN" in line
            and comment not in existing_managed_comments
        )
    if conflicting:
        port_list = ", ".join(str(item[0]) for item in exposed_ports)
        raise RuntimeError(
            f"Unmanaged UFW allow rules already expose managed port(s) {port_list}; "
            "remove them before using --web-interface-source"
        )

    desired_comments: set[str] = set()
    for source in sources:
        for exposed_port, suffix in exposed_ports:
            comment = (
                f"{T3_UFW_RULE_COMMENT_PREFIX}{suffix} "
                f"{exposed_port}/tcp source {source}"
            )
            desired_comments.add(comment)
            if comment in existing_managed_comments:
                continue
            result = run(
                "ufw allow from "
                f"{shlex.quote(source)} to any port {exposed_port} proto tcp "
                f"comment {shlex.quote(comment)}",
                check=False,
                capture_output=True,
            )
            if result.returncode != 0:
                detail = (result.stderr or result.stdout or "").strip()
                raise RuntimeError(
                    f"Could not install T3 Code firewall rule for {source}"
                    + (f": {detail}" if detail else "")
                )
    updated_rules = _ufw_numbered_rules()
    observed_comments = {comment for _number, comment, _line in updated_rules}
    missing = desired_comments - observed_comments
    if missing:
        raise RuntimeError(
            "UFW did not retain all requested T3 Code source rules: "
            + ", ".join(sorted(missing))
        )
    _remove_managed_rules(updated_rules, desired_comments)
    verify_live_ufw_ingress({("tcp", exposed_port): sources for exposed_port, _ in exposed_ports}, run)


def _t3_runtime_path(home: str) -> str:
    return os.path.join(home, *_T3_RUNTIME_RELATIVE_PATH)


def _t3_service_file(home: str) -> str:
    return str(Path(home) / T3_USER_UNIT_RELATIVE)


def _t3_service_drop_in(home: str) -> str:
    return os.path.join(
        home,
        ".config",
        "systemd",
        "user",
        "t3code.service.d",
        "basaltwater.conf",
    )


def _active_t3_binary(home: str) -> str | None:
    """Resolve the immutable executable selected by T3's service manager."""

    state_file = os.path.join(_t3_runtime_path(home), "service-state.json")
    if os.path.islink(state_file) or not os.path.isfile(state_file):
        return None
    try:
        with open(state_file, encoding="utf-8") as file_obj:
            state = json.load(file_obj)
    except (OSError, ValueError):
        return None
    if not isinstance(state, dict) or not has_t3_active_runtime_contract(
        state.get("protocol")
    ):
        return None
    version = state.get("activeVersion")
    if not is_t3_service_version(version):
        return None
    version_root = os.path.join(
        _t3_runtime_path(home),
        "versions",
        version,
    )
    return t3_version_binary(version_root)


def _retained_failed_t3_binary(home: str) -> tuple[str, str] | None:
    """Return a failed immutable update candidate retained by T3's launcher."""

    state_file = os.path.join(_t3_runtime_path(home), "service-state.json")
    if os.path.islink(state_file) or not os.path.isfile(state_file):
        return None
    try:
        with open(state_file, encoding="utf-8") as file_obj:
            state = json.load(file_obj)
    except (OSError, ValueError):
        return None
    if not isinstance(state, dict) or not is_known_t3_service_protocol(
        state.get("protocol")
    ):
        return None
    update = state.get("update")
    if not isinstance(update, dict) or update.get("status") not in {
        "failed",
        "rolled-back",
    }:
        return None
    active_version = state.get("activeVersion")
    target_version = update.get("targetVersion")
    if (
        not is_t3_service_version(active_version)
        or not is_t3_service_version(target_version)
        or target_version == active_version
    ):
        return None
    version_root = os.path.join(
        _t3_runtime_path(home),
        "versions",
        target_version,
    )
    binary = t3_version_binary(version_root)
    if binary is None:
        return None
    return target_version, binary


def _t3_version_root(binary: str) -> str:
    """Return the immutable version root containing an active T3 executable."""

    version_root = t3_version_root(binary)
    if version_root is None:
        raise RuntimeError(f"Invalid T3 Code runtime path: {binary}")
    validate_filesystem_path(version_root, must_exist=True)
    return version_root


def _t3_native_runtime_healthy(
    username: str,
    home: str,
    node_bin: str,
    binary: str,
) -> bool:
    """Load T3's native terminal module with its actual Node runtime."""

    node = os.path.join(node_bin, "node")
    command = t3_native_probe_command(binary, node)
    if command is None:
        return False
    result = _run_as_login_user(
        username,
        home,
        shlex.join(command),
        check=False,
        capture_output=True,
        timeout=_T3_NATIVE_PROBE_TIMEOUT,
        login_shell=False,
    )
    return result.returncode == 0


def _t3_command_failure_detail(
    result: subprocess.CompletedProcess[str],
) -> str:
    """Return bounded diagnostics without discarding the start of command output."""

    def excerpt(value: str | None) -> str:
        text = (value or "").strip()
        if len(text) <= _T3_COMMAND_OUTPUT_EXCERPT_LIMIT:
            return text
        head_length = _T3_COMMAND_OUTPUT_EXCERPT_LIMIT // 2
        tail_length = _T3_COMMAND_OUTPUT_EXCERPT_LIMIT - head_length
        return (
            f"{text[:head_length].rstrip()}\n"
            "... output omitted ...\n"
            f"{text[-tail_length:].lstrip()}"
        )

    parts = [f"exit code {result.returncode}"]
    for label, output in (("stderr", result.stderr), ("stdout", result.stdout)):
        bounded = excerpt(output)
        if bounded:
            parts.append(f"{label}:\n{bounded}")
    return "\n".join(parts)


def _rebuild_t3_native_runtime(
    username: str,
    home: str,
    node_bin: str,
    binary: str,
) -> None:
    """Rebuild native dependencies omitted by npm's lifecycle-script policy."""

    if is_t3_standalone_binary(binary):
        raise RuntimeError(
            "T3 Code standalone archive is incomplete; restore the matching "
            "upstream release archive and rerun setup. Host npm cannot repair "
            "the embedded Node runtime."
        )
    npm = os.path.join(node_bin, "npm")
    if not os.path.isfile(npm) or not os.access(npm, os.X_OK):
        raise RuntimeError("T3 Code native runtime repair requires npm")
    version_root = _t3_version_root(binary)
    packages = " ".join(shlex.quote(package) for package in _T3_NATIVE_PACKAGES)
    with _temporary_t3_npm_config(home) as npm_config:
        result = _run_as_login_user(
            username,
            home,
            "unset npm_config_allow_scripts NPM_CONFIG_ALLOW_SCRIPTS "
            "npm_config_dangerously_allow_all_scripts "
            "NPM_CONFIG_DANGEROUSLY_ALLOW_ALL_SCRIPTS && "
            "export CC=gcc && "
            "export CXX=g++ && "
            f"export NPM_CONFIG_USERCONFIG={shlex.quote(npm_config)} && "
            "export npm_config_foreground_scripts=true && "
            f"{shlex.quote(npm)} rebuild --foreground-scripts "
            f"--prefix {shlex.quote(version_root)} {packages}",
            check=False,
            capture_output=True,
            timeout=_T3_NATIVE_REBUILD_TIMEOUT,
            login_shell=False,
        )
    if result.returncode != 0:
        detail = _t3_command_failure_detail(result)
        raise RuntimeError(f"T3 Code native runtime repair failed:\n{detail}")
    if not _t3_native_runtime_healthy(username, home, node_bin, binary):
        raise RuntimeError(
            "T3 Code native runtime is incomplete after repair; node-pty did not load"
        )


@contextmanager
def _temporary_t3_npm_config(home: str) -> Iterator[str]:
    """Yield a target-readable npm 12 allowlist for one native rebuild."""

    if os.path.islink(home) or not os.path.isdir(home):
        raise RuntimeError(f"Refusing unsafe T3 home directory: {home}")
    owner = os.stat(home, follow_symlinks=False)
    descriptor, path = tempfile.mkstemp(
        prefix=".basaltwater-t3-npmrc-",
        dir=home,
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as file_obj:
            file_obj.write(f"allow-scripts={','.join(_T3_NATIVE_PACKAGES)}\n")
        os.chmod(path, 0o600)
        os.chown(path, owner.st_uid, owner.st_gid)
        yield path
    finally:
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass


@contextmanager
def _temporary_t3_loginctl_shim(home: str, username: str) -> Iterator[str]:
    """Resolve T3's no-argument linger request in a sessionless setup shell."""

    if not validate_username(username):
        raise ValueError(f"Invalid T3 Code linger username: {username}")
    if os.path.islink(home) or not os.path.isdir(home):
        raise RuntimeError(f"Refusing unsafe T3 home directory: {home}")
    real_loginctl = shutil.which("loginctl")
    if real_loginctl is None or not os.path.isabs(real_loginctl):
        raise RuntimeError("T3 Code service setup requires loginctl")
    validate_filesystem_path(real_loginctl, must_exist=True)
    directory = tempfile.mkdtemp(
        prefix=".basaltwater-t3-loginctl-",
        dir=home,
    )
    shim = os.path.join(directory, "loginctl")
    try:
        os.chmod(directory, 0o755)
        descriptor = os.open(
            shim,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL,
            0o755,
        )
        with os.fdopen(descriptor, "w", encoding="utf-8") as file_obj:
            file_obj.write(
                "#!/bin/sh\n"
                'if [ "$#" -eq 1 ] && [ "$1" = "enable-linger" ]; then\n'
                f'  if [ "$({shlex.quote(real_loginctl)} show-user '
                f'{shlex.quote(username)} --property=Linger --value)" '
                '= "yes" ]; then\n'
                "    exit 0\n"
                "  fi\n"
                f"  exec {shlex.quote(real_loginctl)} enable-linger "
                f"{shlex.quote(username)}\n"
                "fi\n"
                f'exec {shlex.quote(real_loginctl)} "$@"\n'
            )
        os.chmod(shim, 0o755)
        yield directory
    finally:
        try:
            os.unlink(shim)
        except FileNotFoundError:
            pass
        try:
            os.rmdir(directory)
        except FileNotFoundError:
            pass


def _t3_loopback_candidates(host: str) -> tuple[str, ...]:
    """Map supported listeners to literal addresses without resolving localhost."""

    host = validate_t3_bind_host("::" if host == "[::]" else host)
    if host == "0.0.0.0":
        return ("127.0.0.1",)
    if host == "::":
        return ("::1",)
    if host == "localhost":
        return ("127.0.0.1", "::1")
    return (host,)


def _t3_local_endpoint_host(
    host: str, port: int, *, require_ok: bool = True,
) -> str | None:
    """Find a local listener; readiness additionally requires HTTP 200."""

    for local_host in _t3_loopback_candidates(host):
        try:
            with open_loopback(
                f"http://{_url_host(local_host)}:{port}/", timeout=2,
            ) as response:
                if not require_ok or response.status == 200:
                    return local_host
        except urllib.error.HTTPError:
            # The pairing portal may require authentication or redirect to HTTPS.
            if not require_ok:
                return local_host
        except (OSError, urllib.error.URLError, TimeoutError, ValueError):
            continue
    return None


def _t3_local_endpoint_reachable(host: str, port: int) -> bool:
    return _t3_local_endpoint_host(host, port) is not None


def _wait_for_t3_service(
    username: str,
    uid: int,
    host: str,
    port: int,
    home: str,
) -> None:
    """Require the user service and endpoint to remain ready across checks."""

    stable_checks = 0
    stable_invocation = None
    started = time.monotonic()
    deadline = started + _T3_READINESS_TIMEOUT
    next_progress = started + _T3_READINESS_PROGRESS_INTERVAL
    failure = f"within {_T3_READINESS_TIMEOUT} seconds"
    while time.monotonic() < deadline:
        service = _user_systemctl(
            username,
            uid,
            "is-active",
            "--quiet",
            T3_SERVICE_NAME,
        )
        if service.returncode == 0 and _t3_local_endpoint_reachable(host, port):
            invocation = _t3_service_invocation(username, uid)
            if invocation is None:
                stable_checks = 0
            else:
                stable_checks = (
                    stable_checks + 1 if invocation == stable_invocation else 1
                )
                stable_invocation = invocation
                if stable_checks >= _T3_READINESS_STABLE_CHECKS:
                    return
        else:
            stable_checks = 0
            if service.returncode != 0 and _user_systemctl(
                username, uid, "is-failed", "--quiet", T3_SERVICE_NAME
            ).returncode == 0:
                failure = "because systemd reports a failed service"
                break
        now = time.monotonic()
        if now >= next_progress:
            print(
                "  Waiting for T3 Code startup "
                f"({int(now - started)}s; database migration may take several minutes)",
                flush=True,
            )
            next_progress = now + _T3_READINESS_PROGRESS_INTERVAL
        if now < deadline:
            time.sleep(min(1, deadline - now))
    service_log = os.path.join(home, ".t3", "userdata", "logs", "boot-service.log")
    raise RuntimeError(
        f"T3 Code user service did not reach stable readiness {failure}; inspect "
        f"{service_log} and 'journalctl --user -u {T3_SERVICE_NAME}.service'"
    )


def _user_systemctl(
    username: str,
    uid: int,
    *arguments: str,
) -> subprocess.CompletedProcess[str]:
    environment = [
        "env",
        f"XDG_RUNTIME_DIR=/run/user/{uid}",
        f"DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/{uid}/bus",
    ]
    return run(
        ["runuser", "-u", username, "--", *environment, "systemctl", "--user", *arguments],
        check=False,
        capture_output=True,
    )


def _ensure_user_manager(username: str, uid: int, *, enable_linger: bool = True) -> None:
    if enable_linger:
        linger = run(["loginctl", "enable-linger", username], check=False, capture_output=True)
        if linger.returncode != 0:
            detail = (linger.stderr or linger.stdout or "").strip()
            raise RuntimeError(f"Could not enable the T3 Code user service: {detail}")
    manager = run(
        ["systemctl", "start", f"user@{uid}.service"],
        check=False,
        capture_output=True,
    )
    if manager.returncode != 0:
        detail = (manager.stderr or manager.stdout or "").strip()
        raise RuntimeError(f"Could not start the T3 Code user manager: {detail}")
    if not os.path.exists(f"/run/user/{uid}/bus"):
        # The user manager may predate installation of the session bus units.
        for arguments in (("daemon-reload",), ("start", "dbus.socket")):
            result = _user_systemctl(username, uid, *arguments)
            if result.returncode != 0:
                detail = (result.stderr or result.stdout or "").strip()
                raise RuntimeError(f"Could not configure the T3 Code user D-Bus socket: {detail}")
    _validate_t3_systemd_directory(username, uid)


def _validate_t3_systemd_directory(username: str, uid: int) -> None:
    """Reject relocated configuration before writing a drop-in upstream ignores."""

    result = run(
        ["runuser", "-u", username, "--", "env",
         f"XDG_RUNTIME_DIR=/run/user/{uid}",
         f"DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/{uid}/bus",
         "busctl", "--user", "--json=short", "get-property",
         "org.freedesktop.systemd1", "/org/freedesktop/systemd1",
         "org.freedesktop.systemd1.Manager", "UnitPath"],
        check=False, capture_output=True, timeout=15,
    )
    try:
        value = json.loads(result.stdout) if result.returncode == 0 else None
        paths = value.get("data") if isinstance(value, dict) else None
        if not isinstance(paths, list) or not all(isinstance(path, str) for path in paths):
            raise ValueError("Invalid systemd unit paths")
        # Match upstream's manager discovery, not the setup shell's XDG value.
        directory = next(
            path.removesuffix(".control") for path in paths
            if os.path.isabs(path) and path.endswith("/systemd/user.control")
            and path.removesuffix(".control") in paths
        )
        validate_filesystem_path(directory)
    except (ValueError, StopIteration) as exc:
        raise RuntimeError(
            "Could not verify the T3 Code systemd configuration directory; "
            "inspect the user manager's D-Bus UnitPath before retrying setup"
        ) from exc
    expected = os.path.dirname(_t3_service_file(pwd.getpwnam(username).pw_dir))
    if os.path.normpath(directory) != os.path.normpath(expected):
        raise RuntimeError(
            "Relocated systemd user configuration is not supported by the "
            "Basaltwater T3 Code adapter; existing T3 configuration was preserved"
        )


def _t3_service_invocation(username: str, uid: int) -> str | None:
    """Identify one service start, independently of the selected runtime version."""

    result = _user_systemctl(
        username, uid, "show", "--property=InvocationID", "--value", T3_SERVICE_NAME
    )
    invocation = (result.stdout or "").strip()
    if result.returncode == 0 and re.fullmatch(r"[0-9a-fA-F]{32}", invocation):
        return invocation.lower()
    return None


class T3ServiceRestartError(RuntimeError):
    def __init__(self, message: str, issue: str = "restart_failed") -> None:
        super().__init__(message)
        self.issue = issue


def _restart_t3_service(username: str, uid: int, home: str, binary: str | None) -> str:
    """Restart the managed service and return the method that ran."""
    validate_filesystem_path(home)
    if not os.path.isabs(home):
        raise T3ServiceRestartError("T3 Code service home must be absolute")
    try:
        base = managed_debian_t3_base(Path(home))
        t3_v2_database(base, uid=uid, allow_symlinks=True)
    except RuntimeError as exc:
        raise T3ServiceRestartError(str(exc), "service_state_unready") from exc
    version = os.path.basename(os.path.dirname(binary)) if binary else ""
    try:
        if binary is None or not (
            is_t3_standalone_binary(binary)
            and is_t3_stable_service_version(version)
            and tuple(map(int, version.split("."))) >= _T3_TUNNEL_HANDOFF_MIN_VERSION
        ):
            result = _user_systemctl(username, uid, "restart", T3_SERVICE_NAME)
            if result.returncode:
                raise T3ServiceRestartError(
                    "Could not restart the T3 Code user service: " + _t3_command_failure_detail(result)
                )
            return "systemctl"

        previous_invocation = _t3_service_invocation(username, uid)
        # T3 tells the outgoing server to retain its Connect tunnel allocation.
        # Run as the target account with its user manager and a clean environment.
        result = run([
            "/usr/sbin/runuser", "-u", username, "--", "/usr/bin/env", "-i",
            f"HOME={home}", f"USER={username}", f"LOGNAME={username}",
            "PATH=/usr/sbin:/usr/bin:/sbin:/bin", f"XDG_RUNTIME_DIR=/run/user/{uid}",
            f"DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/{uid}/bus",
            binary, "service", "restart", "--base-dir", str(base),
        ], check=False, capture_output=True, timeout=180)
        if result.returncode:
            raise T3ServiceRestartError("Could not restart the T3 Code user service through the native CLI")
        # The native CLI can exit successfully after skipping a mismatched unit.
        invocation = _t3_service_invocation(username, uid)
        if invocation is None or invocation == previous_invocation:
            raise T3ServiceRestartError(
                "T3 Code reload did not produce a new user service invocation", "restart_not_observed"
            )
        return "t3_service"
    except T3ServiceRestartError:
        raise
    except (OSError, RuntimeError) as exc:
        raise T3ServiceRestartError("Could not restart the T3 Code user service") from exc


def _remove_legacy_shell_path(home: str, uid: int, gid: int) -> bool:
    bashrc = os.path.join(home, ".bashrc")
    if not os.path.isfile(bashrc) or os.path.islink(bashrc):
        return False
    with open(bashrc, encoding="utf-8") as file_obj:
        existing = file_obj.read()
    marker = (
        "# basaltwater T3 Code runtime\n"
        'export PATH="$HOME/.local/share/basaltwater/t3code/'
        'node_modules/.bin:$PATH"\n'
    )
    if marker not in existing:
        return False
    write_text_atomic(bashrc, existing.replace(marker, ""), mode=0o644)
    os.chown(bashrc, uid, gid)
    return True


def _remove_legacy_npm_runtime(home: str, uid: int) -> bool:
    """Retire setup's old npm copy of T3 once nothing runs from it."""

    path = os.path.join(home, *_LEGACY_T3_NPM_RUNTIME)
    try:
        info = os.lstat(path)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != uid:
            return False
        with directory_fd(path) as descriptor:
            names = set(os.listdir(descriptor))
            manifest = read_json_file("package.json", dir_fd=descriptor, max_bytes=65536)
        dependencies = manifest.get("dependencies") if isinstance(manifest, dict) else None
        # Anything the user added or changed makes the directory theirs to keep.
        if (
            not names <= _LEGACY_T3_NPM_FILES
            or not isinstance(dependencies, dict)
            or set(manifest) != {"name", "private", "dependencies"}
            or manifest["name"] != "infra-tools-t3code-runtime"
            or set(dependencies) != {"t3"}
        ):
            return False
        removed = remove_checked_path(
            path, info, uid=uid, in_use=lambda: process_uses_path(path, uid=uid),
        )
    except FileNotFoundError:
        return False
    except (OSError, ValueError) as exc:
        # The current service does not depend on this cleanup.
        print(f"  Warning: could not remove the unused T3 Code npm runtime: {exc}")
        return False
    if removed:
        print("  ✓ Removed the unused T3 Code npm runtime from an earlier setup")
    return removed


def _node_bin_directory(username: str, home: str) -> str:
    result = _run_as_login_user(
        username,
        home,
        'export NVM_DIR="$HOME/.nvm" && '
        '[ -s "$NVM_DIR/nvm.sh" ] && . "$NVM_DIR/nvm.sh" && '
        'dirname "$(command -v node)"',
        check=False,
        capture_output=True,
        command_stdout_only=True,
        login_shell=False,
    )
    path = (result.stdout or "").strip()
    if result.returncode != 0 or not os.path.isabs(path):
        raise RuntimeError("T3 Code requires Node.js in the target-user login environment")
    validate_filesystem_path(path, must_exist=True)
    version = _run_as_login_user(
        username, home, f"{shlex.quote(os.path.join(path, 'node'))} --version",
        check=False, capture_output=True, timeout=30, command_stdout_only=True,
        login_shell=False,
    )
    if version.returncode != 0 or not is_supported_node((version.stdout or "").strip()):
        raise RuntimeError(f"T3 Code requires managed Node {SUPPORTED_NODE_RANGE} in the target-user login environment")
    return path


def _t3_npx_command(version: str, *arguments: str) -> str:
    command = shlex.join((*_T3_NPX_INNER_ENV, "t3", *arguments))
    return shlex.join(("npx", "--yes", f"--package=t3@{version}", "-c", command))


def _t3_preflight_install_release(username: str, home: str, node_bin: str, database: Path | None) -> str:
    """Return the stable release that accepts the existing V2 database."""
    if database is None:
        return "latest"
    unavailable = f"Could not verify T3 Code compatibility with the existing V2 database. {T3_STATE_RECOVERY}"
    try:
        command = _t3_npx_command(
            "latest", "__service-preflight", "--database-path", str(database),
            "--launcher-protocol", str(_T3_INSTALL_LAUNCHER_PROTOCOL),
        )
        result = _run_as_login_user(
            username, home, f'export PATH={shlex.quote(node_bin)}:"$PATH" && {command}',
            check=False, capture_output=True, timeout=_T3_INSTALL_PREFLIGHT_TIMEOUT,
            command_stdout_only=True, login_shell=False,
        )
        payload = json.loads(result.stdout or "") if result.returncode == 0 else None
    except (OSError, TypeError, ValueError) as exc:
        raise RuntimeError(unavailable) from exc
    if not isinstance(payload, dict) or not is_t3_stable_service_version(payload.get("version")):
        raise RuntimeError(unavailable)
    version = payload["version"]
    if payload.get("status") == "blocked":
        # Upstream's reason can contain private migration details.
        raise RuntimeError(f"T3 Code {version} preflight refused the existing V2 database. {T3_STATE_RECOVERY}")
    protocol = payload.get("launcherProtocol")
    if (
        payload.get("status") != "ready"
        or type(protocol) is not int
        or protocol != _T3_INSTALL_LAUNCHER_PROTOCOL
    ):
        raise RuntimeError(unavailable)
    return version


def _require_t3_service_environment(username: str, home: str, host: str, port: int) -> None:
    """Verify the effective listener before setup can restart the service."""
    def probe(base_dir: str) -> subprocess.CompletedProcess[str] | None:
        binary = _active_t3_binary(home)
        node = None
        if binary is None or not is_t3_standalone_binary(binary):
            node = os.path.join(_node_bin_directory(username, home), "node")
        command = t3_service_environment_probe_command(binary, node, base_dir, host, port)
        if command is None:
            return None
        return _run_as_login_user(
            username, home, shlex.join(command), check=False,
            capture_output=True, timeout=_T3_NATIVE_PROBE_TIMEOUT,
            command_stdout_only=True, login_shell=False,
        )

    ready, error = inspect_t3_service_environment(home, probe)
    if not ready:
        raise RuntimeError(error)


def _install_t3_npm_shim(
    home: str,
    node_bin: str,
    uid: int,
    gid: int,
    *,
    before_change: Callable[[], None] | None = None,
) -> tuple[str, bool]:
    """Allow only T3's native scripts during immutable runtime staging."""

    if os.path.islink(home) or not os.path.isdir(home):
        raise RuntimeError(f"Refusing unsafe T3 home directory: {home}")
    real_npm = os.path.join(node_bin, "npm")
    if not os.path.isfile(real_npm) or not os.access(real_npm, os.X_OK):
        raise RuntimeError("T3 Code service updates require npm")
    validate_filesystem_path(real_npm, must_exist=True)
    current = home
    for component in (".local", "share", "basaltwater", "t3-npm", "bin"):
        current = os.path.join(current, component)
        if os.path.lexists(current):
            if os.path.islink(current) or not os.path.isdir(current):
                raise RuntimeError(f"Refusing unsafe T3 npm shim directory: {current}")
        else:
            os.mkdir(current, mode=0o755)
        os.chown(current, uid, gid)

    runtime_versions = os.path.join(_t3_runtime_path(home), "versions")
    wrapper = os.path.join(current, "npm")
    content = f"""#!/bin/bash
set -eu
real_npm={shlex.quote(real_npm)}
runtime_versions={shlex.quote(runtime_versions)}
prefix=
package=
expect_prefix=false
for argument in "$@"; do
  if "$expect_prefix"; then
    prefix=$argument
    expect_prefix=false
    continue
  fi
  case "$argument" in
    --prefix) expect_prefix=true ;;
    --prefix=*) prefix=${{argument#--prefix=}} ;;
    t3@*) package=$argument ;;
  esac
done
staging=
case "$prefix" in
  "$runtime_versions"/.staging-*) staging=${{prefix##*/}} ;;
esac
if [ "${{1-}}" = install ] \
  && [[ "$staging" =~ ^\\.staging-[0-9A-Za-z_-]+$ ]] \
  && [[ "$package" =~ ^t3@(0|[1-9][0-9]*)\\.(0|[1-9][0-9]*)\\.(0|[1-9][0-9]*)([-+][0-9A-Za-z.-]+)?$ ]]; then
  if [ -L "$prefix" ] || [ ! -d "$prefix" ]; then
    echo "Refusing unsafe T3 npm staging directory: $prefix" >&2
    exit 1
  fi
  npm_config="$prefix/.npmrc"
  if [ -e "$npm_config" ] || [ -L "$npm_config" ]; then
    echo "Refusing existing T3 npm staging policy: $npm_config" >&2
    exit 1
  fi
  umask 077
  set -o noclobber
  printf '%s\\n' \
    'allow-scripts={','.join(_T3_NATIVE_PACKAGES)}' \
    'dangerously-allow-all-scripts=false' \
    'ignore-scripts=false' > "$npm_config"
  set +o noclobber
  status=0
  /usr/bin/env \
    -u npm_config_allow_scripts \
    -u NPM_CONFIG_ALLOW_SCRIPTS \
    -u npm_config_dangerously_allow_all_scripts \
    -u NPM_CONFIG_DANGEROUSLY_ALLOW_ALL_SCRIPTS \
    -u npm_config_ignore_scripts \
    -u NPM_CONFIG_IGNORE_SCRIPTS \
    "$real_npm" "$@" || status=$?
  rm -- "$npm_config"
  exit "$status"
fi
exec "$real_npm" "$@"
"""
    changed = _write_executable_if_changed(wrapper, content, before_change=before_change)
    os.chown(wrapper, uid, gid)
    return current, changed


def _t3_service_path(home: str, node_bin: str, npm_shim_bin: str) -> str:
    return os.pathsep.join((
        npm_shim_bin, node_bin,
        os.path.join(home, ".opencode", "bin"),
        os.path.join(home, ".local", "bin"),
        "/usr/local/sbin", "/usr/local/bin", "/usr/sbin", "/usr/bin", "/sbin", "/bin",
    ))


def _prepare_t3_opencode(username: str, home: str, service_path: str, expected: str) -> None:
    """Resolve as the service user before loading plugins or touching the shared database."""
    from lib.opencode_version import opencode_version

    validate_filesystem_path(expected)
    command = [
        "runuser", "-u", username, "--", "/usr/bin/env", "-i", f"HOME={home}",
        f"USER={username}", f"LOGNAME={username}", f"PATH={service_path}",
        "NO_COLOR=1", "OPENCODE_DISABLE_AUTOUPDATE=true", "OPENCODE_CONFIG_CONTENT={}",
    ]
    lookup = run_probe([*command, "/bin/bash", "-c", "type -P opencode"], cwd=home)
    path = lookup.output.removesuffix("\n")
    if lookup.issue or not os.path.isabs(path) or "\n" in path:
        raise RuntimeError("OpenCode is missing from the managed T3 service PATH. Check the target user's installation.")
    # An npm installation can shadow the qualified binary. Starting another
    # major version to inspect the catalog could migrate the user's database.
    if os.path.realpath(path) != os.path.realpath(expected):
        raise RuntimeError(
            "T3 and setup resolve different OpenCode executables. Check Node, ~/.opencode/bin "
            "and ~/.local/bin for competing installations before starting T3."
        )

    # The user may have disabled the managed context hook and its version check.
    version = run_probe([*command, path, "--version"], cwd=home, timeout=20)
    parsed = opencode_version(version.output)
    if version.issue or not parsed:
        raise RuntimeError("OpenCode version check failed on the managed T3 service PATH")
    if parsed[0] not in (1, 2):
        print("  Skipping catalog preparation for an unknown OpenCode major. Check the selected version in T3.")
        return

    # Complete the first load without starting a persistent 2.x service.
    args = ["models", "--standalone"] if parsed[0] == 2 else ["models"]
    print("  Preparing the OpenCode catalog for T3 (first load can take a few minutes)", flush=True)
    catalog = run_probe([*command, path, *args], cwd=home, timeout=180)
    if catalog.issue or not any(re.fullmatch(r"[^/\s]+/\S+", line) for line in catalog.output.splitlines()):
        print(f"  Warning: OpenCode catalog unavailable. Check 'opencode {' '.join(args)}' as the target user "
              "and refresh provider status in T3 after plugin installation.")
    else:
        print("  OpenCode catalog loaded. Verify model access in T3.")


def _configure_t3_service_drop_in(
    home: str,
    workspace: str,
    host: str,
    port: int,
    node_bin: str,
    npm_shim_bin: str,
    uid: int,
    gid: int,
    *,
    before_change: Callable[[], None] | None = None,
) -> bool:
    validate_filesystem_path(T3_SERVICE_LOG_FILTER_SCRIPT, must_exist=True)
    with open(T3_SERVICE_LOG_FILTER_SCRIPT, "rb") as filter_file:
        filter_revision = hashlib.sha256(filter_file.read()).hexdigest()
    path = _t3_service_drop_in(home)
    parent = os.path.dirname(path)
    current = home
    for component in (".config", "systemd", "user", "t3code.service.d"):
        current = os.path.join(current, component)
        if os.path.lexists(current):
            if os.path.islink(current) or not os.path.isdir(current):
                raise RuntimeError(
                    f"Refusing unsafe T3 service configuration: {current}"
                )
        else:
            os.mkdir(current, mode=0o755)
        os.chown(current, uid, gid)
    environment_path = _t3_service_path(home, node_bin, npm_shim_bin)
    content = f"""# Managed by basaltwater
# T3 log filter revision {filter_revision}
[Service]
WorkingDirectory={workspace}
Environment=T3CODE_HOST={host}
Environment=T3CODE_PORT={port}
Environment=T3CODE_NO_BROWSER=true
Environment=GH_CONFIG_DIR={home}/.config/gh
Environment=CC=gcc
Environment=CXX=g++
Environment=npm_config_strict_allow_scripts=false
UnsetEnvironment=npm_config_allow_scripts NPM_CONFIG_ALLOW_SCRIPTS npm_config_dangerously_allow_all_scripts NPM_CONFIG_DANGEROUSLY_ALLOW_ALL_SCRIPTS
Environment=PATH={environment_path}
ExecStartPre=/usr/bin/python3 -I {T3_SERVICE_LOG_FILTER_SCRIPT} sanitize-log
ExecStart=
ExecStart=/usr/bin/python3 -I {T3_SERVICE_LOG_FILTER_SCRIPT} upstream
"""
    changed = _write_text_if_changed(path, content, 0o644, before_change=before_change)
    os.chown(parent, uid, gid)
    os.chown(path, uid, gid)
    return changed


@contextmanager
def _t3_reconciliation_path(home: str, uid: int, gid: int) -> Iterator[str]:
    """Serialize setup and anchor its private recovery files to a safe directory."""

    parent = home
    for component in (".config", "systemd", "user"):
        parent = os.path.join(parent, component)
        with directory_fd(parent, create=True) as parent_fd:
            os.fchown(parent_fd, uid, gid)
    with directory_fd(parent, create=True) as parent_fd:
        anchored_parent = f"/proc/self/fd/{parent_fd}"
        path = os.path.join(anchored_parent, ".basaltwater-t3-reconcile.json")
        try:
            descriptor = os.open(
                path + ".lock",
                os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
                0o600,
            )
        except OSError as exc:
            raise RuntimeError(f"Unsafe T3 Code reconciliation lock in {parent}") from exc
        try:
            info = os.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise RuntimeError(f"Unsafe T3 Code reconciliation lock in {parent}")
            os.fchmod(descriptor, 0o600)
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise RuntimeError("T3 Code setup is already running") from exc
            yield path
        finally:
            os.close(descriptor)


def _load_t3_reconciliation(path: str) -> dict | None:
    """Preserve and reject unsafe or unsupported recovery evidence."""

    try:
        info = os.lstat(path)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or stat.S_IMODE(info.st_mode) != 0o600
        ):
            raise ValueError("Reconciliation state must be a private regular file")
        value = read_json_file(path, max_bytes=4096)
        if (
            not isinstance(value, dict)
            or set(value) != {"version", "original_invocation", "reload_confirmed"}
            or type(value["version"]) is not int
            or value["version"] != 1
            or type(value["reload_confirmed"]) is not bool
            or (
                value["original_invocation"] is not None
                and (
                    not isinstance(value["original_invocation"], str)
                    or re.fullmatch(r"[0-9a-f]{32}", value["original_invocation"]) is None
                )
            )
        ):
            raise ValueError("Unsupported reconciliation record")
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        display_path = os.path.join(os.path.realpath(os.path.dirname(path)), os.path.basename(path))
        raise RuntimeError(f"Invalid T3 Code reconciliation state: {display_path}") from exc
    return value


def _install_t3_service(
    home: str,
    username: str,
    uid: int,
    gid: int,
    workspace: str,
    host: str,
    port: int,
    *,
    refresh: bool = False,
    opencode_path: str | None = None,
) -> str:
    """Install or update T3 through its supported per-user service manager."""

    host = validate_t3_bind_host(host)
    t3_v2_database(managed_debian_t3_base(Path(home)), uid=uid, allow_symlinks=True)
    with _t3_reconciliation_path(home, uid, gid) as reconciliation_path:
        return _install_locked_t3_service(
            home, username, uid, gid, workspace, host, port,
            reconciliation_path, refresh=refresh, opencode_path=opencode_path,
        )


def _install_locked_t3_service(
    home: str,
    username: str,
    uid: int,
    gid: int,
    workspace: str,
    host: str,
    port: int,
    reconciliation_path: str,
    *,
    refresh: bool = False,
    opencode_path: str | None = None,
) -> str:
    base = managed_debian_t3_base(Path(home))
    database = t3_v2_database(base, uid=uid, allow_symlinks=True)
    pending = _load_t3_reconciliation(reconciliation_path)
    required_t3_packages = ("dbus-user-session", "build-essential", "python3")
    if missing := missing_packages(required_t3_packages):
        os.environ["DEBIAN_FRONTEND"] = "noninteractive"
        result = run(["apt-get", "install", "-y", "-qq", *missing], check=False)
        still_missing = missing_packages(required_t3_packages)
        if result.returncode != 0 or still_missing:
            failed = still_missing[0] if still_missing else missing[0]
            raise RuntimeError(f"Could not install {failed}, required by T3 Code")

    _ensure_user_manager(username, uid)
    node_bin = _node_bin_directory(username, home)
    service_file = _t3_service_file(home)
    service_was_present = os.path.isfile(service_file)
    previous_binary = _active_t3_binary(home)
    update_needed = refresh or previous_binary is None or not service_was_present
    install_release = (
        _t3_preflight_install_release(username, home, node_bin, database) if update_needed else None
    )
    previous_invocation = (
        _t3_service_invocation(username, uid) if service_was_present else None
    )
    config_marked = False

    def before_config_change() -> None:
        nonlocal pending, config_marked
        if config_marked:
            return
        pending = {
            "version": 1,
            "original_invocation": previous_invocation,
            "reload_confirmed": False,
        }
        write_json_atomic(reconciliation_path, pending, mode=0o600)
        config_marked = True

    npm_shim_bin, npm_shim_changed = _install_t3_npm_shim(
        home,
        node_bin,
        uid,
        gid,
        before_change=before_config_change,
    )
    if opencode_path is not None:
        _prepare_t3_opencode(username, home, _t3_service_path(home, node_bin, npm_shim_bin), opencode_path)
    drop_in_changed = _configure_t3_service_drop_in(
        home,
        workspace,
        host,
        port,
        node_bin,
        npm_shim_bin,
        uid,
        gid,
        before_change=before_config_change,
    )
    if pending is not None:
        drop_in_reload = _user_systemctl(username, uid, "daemon-reload")
        if drop_in_reload.returncode != 0:
            raise RuntimeError("Could not load the T3 Code log-filter service configuration")
        if not pending["reload_confirmed"]:
            # A start before this reload cannot prove it loaded the new files.
            # Sample after reload so a start racing reload is not falsely cleared.
            pending["original_invocation"] = _t3_service_invocation(username, uid)
            pending["reload_confirmed"] = True
            write_json_atomic(reconciliation_path, pending, mode=0o600)
        previous_invocation = _t3_service_invocation(username, uid)
    update_failed = False

    legacy_present = os.path.lexists(LEGACY_T3_SERVICE_FILE)
    if legacy_present and (
        os.path.islink(LEGACY_T3_SERVICE_FILE)
        or not os.path.isfile(LEGACY_T3_SERVICE_FILE)
    ):
        raise RuntimeError(
            f"Refusing unsafe legacy service file: {LEGACY_T3_SERVICE_FILE}"
        )
    if legacy_present:
        try:
            stopped = run(
                ["systemctl", "stop", f"{LEGACY_T3_SERVICE_NAME}.service"],
                check=False,
                capture_output=True,
                timeout=60,
            )
        except TimeoutError as exc:
            raise RuntimeError(
                "Legacy T3 Code service stop timed out after 60 seconds; "
                "resolve the service stop before retrying setup"
            ) from exc
        if stopped.returncode != 0:
            raise RuntimeError(
                "Could not stop legacy T3 Code service before migration: "
                + _t3_command_failure_detail(stopped)
            )

    try:
        retained_candidate = _retained_failed_t3_binary(home)
        if retained_candidate is not None:
            candidate_version, candidate_binary = retained_candidate
            try:
                if not _t3_native_runtime_healthy(
                    username, home, node_bin, candidate_binary,
                ):
                    _rebuild_t3_native_runtime(
                        username,
                        home,
                        node_bin,
                        candidate_binary,
                    )
                    print(
                        "  ✓ Repaired retained T3 Code "
                        f"v{candidate_version} update candidate"
                    )
            except (RuntimeError, TimeoutError):
                # A superseded candidate must not prevent a newer update
                # or validation of the working active runtime below.
                print(
                    "  ⚠ Could not repair retained T3 Code "
                    f"v{candidate_version} update candidate; "
                    "continuing with managed runtime checks"
                )
        if install_release is not None:
            with _temporary_t3_loginctl_shim(home, username) as shim_path:
                install_command = _t3_npx_command(
                    install_release, "service", "install", "--base-dir", str(base),
                )
                result = _run_as_login_user(
                    username,
                    home,
                    'export NVM_DIR="$HOME/.nvm" && '
                    '[ -s "$NVM_DIR/nvm.sh" ] && . "$NVM_DIR/nvm.sh" && '
                    f'export PATH={shlex.quote(shim_path)}:'
                    f'{shlex.quote(npm_shim_bin)}:"$PATH" && '
                    'unset npm_config_dangerously_allow_all_scripts '
                    'NPM_CONFIG_DANGEROUSLY_ALLOW_ALL_SCRIPTS '
                    'npm_config_allow_scripts NPM_CONFIG_ALLOW_SCRIPTS && '
                    'export CC=gcc && '
                    'export CXX=g++ && '
                    'export npm_config_strict_allow_scripts=false && '
                    'export npm_config_foreground_scripts=true && '
                    f'export XDG_RUNTIME_DIR=/run/user/{uid} && '
                    f'export DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/{uid}/bus && '
                    f"{install_command}",
                    check=False,
                    capture_output=True,
                    login_shell=False,
                )
            if result.returncode != 0:
                detail = _t3_command_failure_detail(result)
                binary = _active_t3_binary(home)
                can_retain_runtime = (
                    refresh
                    and previous_binary is not None
                    and service_was_present
                    and binary is not None
                    and os.path.isfile(service_file)
                )
                if not can_retain_runtime:
                    raise RuntimeError(f"T3 Code service update failed:\n{detail}")
                update_failed = True
                print(
                    "  ⚠ T3 Code updater failed "
                    f"(exit code {result.returncode}); retaining the valid "
                    "managed runtime"
                )
                print(
                    "\n".join(
                        f"    {line}" for line in detail.splitlines()
                    )
                )
        binary = _active_t3_binary(home)
        if binary is None:
            raise RuntimeError("T3 Code did not create a valid managed runtime")
        native_repaired = False
        if not _t3_native_runtime_healthy(username, home, node_bin, binary):
            if not is_t3_standalone_binary(binary):
                stopped = _user_systemctl(username, uid, "stop", T3_SERVICE_NAME)
                if stopped.returncode != 0:
                    detail = _t3_command_failure_detail(stopped)
                    raise RuntimeError(
                        "Could not stop the T3 Code user service before native repair:\n"
                        + detail
                    )
            _rebuild_t3_native_runtime(username, home, node_bin, binary)
            native_repaired = True
        daemon_reload = _user_systemctl(username, uid, "daemon-reload")
        if daemon_reload.returncode != 0:
            raise RuntimeError("Could not reload the T3 Code user service")
        enable = _user_systemctl(username, uid, "enable", T3_SERVICE_NAME)
        if enable.returncode != 0:
            raise RuntimeError("Could not enable the T3 Code user service")
        # The updater can start a new runtime or repair the same version's
        # launcher. Either start loads our preinstalled drop-in, and another
        # restart would interrupt its database migration unnecessarily.
        current_invocation = (
            _t3_service_invocation(username, uid)
            if update_needed or pending is not None
            else None
        )
        binary_changed = binary != previous_binary
        restart_pending = update_needed and os.path.lexists(
            os.path.join(_t3_runtime_path(home), ".restart-pending")
        )
        # Repointing service-state.json does not prove activation: 0.1.7 can
        # leave the old invocation running with .restart-pending recorded.
        # Prefer systemd identity; retain the version fallback only when that
        # identity is unavailable and upstream reports no pending restart.
        updater_started_service = update_needed and (
            (
                binary_changed
                and current_invocation is None
                and not restart_pending
            ) or (
                current_invocation is not None
                and (previous_invocation is not None or not service_was_present)
                and current_invocation != previous_invocation
            )
        )
        config_applied = pending is not None and (
            pending["original_invocation"] is not None
            and current_invocation is not None
            and current_invocation != pending["original_invocation"]
        )
        # An unchanged refresh only needs the reload queued after setup.
        action = (
            "restart"
            if native_repaired
            or (
                update_needed and (binary_changed or restart_pending)
                and not updater_started_service
            )
            or (
                (pending is not None or drop_in_changed or npm_shim_changed)
                and not config_applied
                and not updater_started_service
            )
            else "start"
        )
        if action == "restart":
            _restart_t3_service(username, uid, home, binary)
        else:
            service_result = _user_systemctl(username, uid, "start", T3_SERVICE_NAME)
            if service_result.returncode != 0:
                detail = (service_result.stderr or service_result.stdout or "").strip()
                raise RuntimeError(f"Could not start the T3 Code user service: {detail}")
        _wait_for_t3_service(username, uid, host, port, home)
        if pending is not None:
            invocation = _t3_service_invocation(username, uid)
            if (
                invocation is not None
                and invocation != pending["original_invocation"]
                and (
                    pending["original_invocation"] is not None
                    or action == "restart"
                    or not service_was_present
                )
                and _load_t3_reconciliation(reconciliation_path) == pending
            ):
                remove_file_durable(reconciliation_path)
    except Exception:
        if legacy_present:
            _user_systemctl(username, uid, "stop", T3_SERVICE_NAME)
            run(
                ["systemctl", "start", f"{LEGACY_T3_SERVICE_NAME}.service"],
                check=False,
                capture_output=True,
            )
        raise

    if legacy_present:
        disabled = run(
            ["systemctl", "disable", f"{LEGACY_T3_SERVICE_NAME}.service"],
            check=False,
            capture_output=True,
        )
        if disabled.returncode != 0:
            _user_systemctl(username, uid, "stop", T3_SERVICE_NAME)
            run(
                ["systemctl", "start", f"{LEGACY_T3_SERVICE_NAME}.service"],
                check=False,
                capture_output=True,
            )
            raise RuntimeError("Could not disable the legacy T3 Code service")
        os.remove(LEGACY_T3_SERVICE_FILE)
        run(["systemctl", "daemon-reload"])
        run(
            ["systemctl", "reset-failed", f"{LEGACY_T3_SERVICE_NAME}.service"],
            check=False,
            capture_output=True,
        )
    _remove_legacy_shell_path(home, uid, gid)
    legacy_wrapper = os.path.join(home, ".local", "bin", "basaltwater-t3code-web")
    if os.path.isfile(legacy_wrapper) and not os.path.islink(legacy_wrapper):
        with open(legacy_wrapper, encoding="utf-8") as file_obj:
            if ".local/share/basaltwater/t3code" in file_obj.read():
                os.remove(legacy_wrapper)
    _remove_legacy_npm_runtime(home, uid)

    if update_failed and native_repaired:
        status = "retained and repaired after updater failure"
    elif update_failed:
        status = "retained and validated after updater failure"
    elif binary_changed or updater_started_service or restart_pending:
        status = "updated"
    elif native_repaired:
        status = "repaired"
    else:
        status = "already healthy"
    print(f"  ✓ T3 Code user service {status} for {username}")
    return binary


def _write_executable_if_changed(
    path: str, content: str, *, before_change: Callable[[], None] | None = None,
) -> bool:
    """Atomically write a managed user executable without following symlinks."""

    if os.path.lexists(path) and (
        os.path.islink(path) or not os.path.isfile(path)
    ):
        raise RuntimeError(f"Refusing unsafe managed executable: {path}")
    changed = True
    try:
        with open(path, encoding="utf-8") as file_obj:
            changed = file_obj.read() != content
    except FileNotFoundError:
        pass
    if changed:
        if before_change is not None:
            before_change()
        descriptor, temporary = tempfile.mkstemp(
            prefix=f".{os.path.basename(path)}-", dir=os.path.dirname(path)
        )
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as file_obj:
                file_obj.write(content)
            os.chmod(temporary, 0o755)
            os.replace(temporary, path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
    else:
        os.chmod(path, 0o755)
    return changed


def _write_passthrough_wrapper(path: str, home: str) -> bool:
    """Write a stable launcher that follows T3's selected service version."""

    runtime = _t3_runtime_path(home)
    version_root = os.path.join(runtime, "versions")
    python_command = (
        "import json,os,re,sys; "
        'value=json.load(open(sys.argv[1], encoding="utf-8")); '
        f"minimum_protocol={T3_MINIMUM_ACTIVE_SERVICE_PROTOCOL}; "
        'assert isinstance(value,dict) and type(value.get("protocol")) is int '
        'and value["protocol"] >= minimum_protocol; '
        'version=value.get("activeVersion"); '
        "assert isinstance(version,str) and re.fullmatch("
        f"{json.dumps(T3_VERSION_PATTERN.pattern)},version); "
        'version_root=os.path.join(sys.argv[2],version); '
        f"paths={json.dumps(T3_VERSION_EXECUTABLES)}; "
        'binary=next((path for relative in paths '
        'for path in (os.path.join(version_root,*relative),) '
        'if os.path.isfile(path) and os.access(path,os.X_OK)),None); '
        'assert binary is not None, "T3 Code runtime is unavailable"; '
        'print(binary)'
    )
    content = (
        "#!/bin/sh\n"
        "set -eu\n"
        f"export HOME={shlex.quote(home)}\n"
        'export NVM_DIR="$HOME/.nvm"\n'
        '[ -s "$NVM_DIR/nvm.sh" ] && . "$NVM_DIR/nvm.sh"\n'
        f"{_T3_GH_CONFIG_EXPORT}\n"
        f"state={shlex.quote(os.path.join(runtime, 'service-state.json'))}\n"
        f"versions_root={shlex.quote(version_root)}\n"
        f"binary=$(python3 -c {shlex.quote(python_command)} "
        '"$state" "$versions_root")\n'
        'exec "$binary" "$@"\n'
    )
    return _write_executable_if_changed(path, content)


def _install_t3_cli_launcher(home: str, uid: int, gid: int) -> bool:
    """Expose the managed runtime on PATH while preserving existing commands."""

    launcher = os.path.join(home, ".local", "bin", "t3")
    validate_filesystem_path(launcher)
    target = "basaltwater-t3code-pairing-provider"
    try:
        # Exclusive creation also preserves dangling links and concurrent installs.
        os.symlink(target, launcher)
    except FileExistsError:
        if not (os.path.islink(launcher) and os.readlink(launcher) == target):
            print(
                "  Keeping existing ~/.local/bin/t3; managed CLI remains available "
                "as ~/.local/bin/basaltwater-t3code-pairing-provider"
            )
        return False
    os.lchown(launcher, uid, gid)
    return True


def _url_host(host: str) -> str:
    return f"[{host}]" if ":" in host and not host.startswith("[") else host


def _t3_pairing_urls(target_host: str, bind_host: str, port: int) -> tuple[str, str]:
    if bind_host == "0.0.0.0":
        local_host = "127.0.0.1"
        public_host = target_host
    elif bind_host in {"::", "[::]"}:
        local_host = "::1"
        public_host = target_host
    else:
        local_host = bind_host
        public_host = bind_host
    return (
        f"http://{_url_host(local_host)}:{port}",
        f"http://{_url_host(public_host)}:{port}",
    )


def _write_admin_pair_wrapper(
    path: str,
    home: str,
    workspace: str,
    t3_cli_wrapper: str,
    server_url: str,
    base_url: str,
) -> bool:
    content = (
        "#!/bin/bash\n"
        "set -eu\n"
        f"export HOME={shlex.quote(home)}\n"
        f"cd {shlex.quote(workspace)}\n"
        f"exec /usr/bin/python3 {shlex.quote(T3_ADMIN_PAIR_SCRIPT)} "
        f"--t3-binary {shlex.quote(t3_cli_wrapper)} "
        f"--base-dir {shlex.quote(os.path.join(home, '.t3'))} "
        f"--server-url {shlex.quote(server_url)} "
        f'--base-url {shlex.quote(base_url)} "$@"\n'
    )
    return _write_executable_if_changed(path, content)


def _write_text_if_changed(
    path: str, content: str, mode: int,
    *, before_change: Callable[[], None] | None = None,
) -> bool:
    if os.path.islink(path):
        raise RuntimeError(f"Refusing symlinked managed configuration: {path}")
    try:
        with open(path, encoding="utf-8") as file_obj:
            changed = file_obj.read() != content
    except OSError:
        changed = True
    if changed:
        if before_change is not None:
            before_change()
        write_text_atomic(path, content, mode=mode)
    else:
        os.chmod(path, mode)
    return changed


def _ensure_t3_agent_skill(config: SetupConfig) -> bool:
    """Install managed agent-VM workflow skills for compatible agents."""

    return install_managed_agent_skills(
        config.username,
        config.selected_agent_tools(),
        (
            *agent_workflow_skill_names(config),
            *T3_CAPABILITY_AGENT_SKILL_NAMES,
        ),
        source_root=T3_AGENT_SKILLS_ROOT,
        reconcile_skill_names=BROWSER_AGENT_SKILL_NAMES,
    )


def _validate_htpasswd_file(path: str) -> None:
    if os.path.islink(path) or not os.path.isfile(path):
        raise RuntimeError(f"Device-pairing auth must be a regular file: {path}")
    if os.path.getsize(path) > 64 * 1024:
        raise RuntimeError("Device-pairing auth file exceeds the size limit")
    try:
        with open(path, encoding="utf-8") as file_obj:
            records = [
                line.rstrip("\n") for line in file_obj if line.rstrip("\n")
            ]
    except UnicodeDecodeError as exc:
        raise RuntimeError("Device-pairing auth file must be UTF-8 text") from exc
    if not records:
        raise RuntimeError("Device-pairing auth file has no user records")
    for record in records:
        username, separator, password_hash = record.partition(":")
        if (
            not separator
            or not validate_username(username)
            or not password_hash.startswith("$")
            or any(
                ord(character) < 32 or ord(character) == 127
                for character in record
            )
        ):
            raise RuntimeError("Device-pairing auth file contains an invalid record")


def _replace_pairing_auth_file(payload: bytes) -> None:
    descriptor, temporary = tempfile.mkstemp(
        prefix=".htpasswd-", dir=DEVICE_PAIRING_CONFIG_DIR
    )
    try:
        with os.fdopen(descriptor, "wb") as file_obj:
            file_obj.write(payload)
        os.chmod(temporary, 0o640)
        os.replace(temporary, DEVICE_PAIRING_AUTH_FILE)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _install_pairing_auth_file() -> tuple[bool, bytes | None]:
    if os.path.lexists(DEVICE_PAIRING_CONFIG_DIR) and (
        os.path.islink(DEVICE_PAIRING_CONFIG_DIR)
        or not os.path.isdir(DEVICE_PAIRING_CONFIG_DIR)
    ):
        raise RuntimeError(
            f"Refusing unsafe device-pairing config path: {DEVICE_PAIRING_CONFIG_DIR}"
        )
    os.makedirs(DEVICE_PAIRING_CONFIG_DIR, mode=0o750, exist_ok=True)
    source_available = os.path.lexists(DEVICE_PAIRING_PAYLOAD_FILE)
    previous_payload = None
    if source_available:
        _validate_htpasswd_file(DEVICE_PAIRING_PAYLOAD_FILE)
        with open(DEVICE_PAIRING_PAYLOAD_FILE, "rb") as source_file:
            payload = source_file.read()
        existing = None
        if os.path.lexists(DEVICE_PAIRING_AUTH_FILE):
            if os.path.islink(DEVICE_PAIRING_AUTH_FILE) or not os.path.isfile(
                DEVICE_PAIRING_AUTH_FILE
            ):
                raise RuntimeError(
                    "Refusing unsafe device-pairing auth destination: "
                    f"{DEVICE_PAIRING_AUTH_FILE}"
                )
            with open(DEVICE_PAIRING_AUTH_FILE, "rb") as destination_file:
                existing = destination_file.read()
            previous_payload = existing
        changed = existing != payload
        if changed:
            _replace_pairing_auth_file(payload)
    else:
        if not os.path.exists(DEVICE_PAIRING_AUTH_FILE):
            raise RuntimeError(
                "Device pairing needs --device-pairing-auth-file on first setup "
                "or credentials entered through --interactive"
            )
        _validate_htpasswd_file(DEVICE_PAIRING_AUTH_FILE)
        with open(DEVICE_PAIRING_AUTH_FILE, "rb") as destination_file:
            previous_payload = destination_file.read()
        changed = False

    web_account = pwd.getpwnam("www-data")
    os.chown(DEVICE_PAIRING_CONFIG_DIR, 0, web_account.pw_gid)
    os.chmod(DEVICE_PAIRING_CONFIG_DIR, 0o750)
    os.chown(DEVICE_PAIRING_AUTH_FILE, 0, web_account.pw_gid)
    os.chmod(DEVICE_PAIRING_AUTH_FILE, 0o640)
    return changed, previous_payload


def _restore_pairing_auth_file(previous_payload: bytes | None) -> None:
    if previous_payload is None:
        if os.path.exists(DEVICE_PAIRING_AUTH_FILE):
            os.remove(DEVICE_PAIRING_AUTH_FILE)
        return
    _replace_pairing_auth_file(previous_payload)
    web_account = pwd.getpwnam("www-data")
    os.chown(DEVICE_PAIRING_AUTH_FILE, 0, web_account.pw_gid)
    os.chmod(DEVICE_PAIRING_AUTH_FILE, 0o640)


def _nginx_listen_address(host: str, port: int) -> str:
    if ":" in host and not host.startswith("["):
        return f"[{host}]:{port}"
    return f"{host}:{port}"


def _existing_pairing_t3_https_port() -> int | None:
    """Retain the last validated T3 HTTPS port during reconciliation."""

    if os.path.islink(DEVICE_PAIRING_PROVIDERS_FILE):
        raise RuntimeError(
            "Refusing symlinked device-pairing provider configuration: "
            f"{DEVICE_PAIRING_PROVIDERS_FILE}"
        )
    try:
        with open(DEVICE_PAIRING_PROVIDERS_FILE, encoding="utf-8") as file_obj:
            providers = json.load(file_obj)
        t3_provider = providers["providers"]["t3code"]
        https_port = t3_provider.get("https_public_port")
    except (KeyError, OSError, TypeError, ValueError):
        return None
    if (
        not isinstance(https_port, int)
        or isinstance(https_port, bool)
        or not 1024 <= https_port <= 65535
    ):
        return None
    return https_port


def _pairing_broker_restart_path() -> str:
    path = os.path.join(DEVICE_PAIRING_CONFIG_DIR, ".broker-restart-pending")
    if os.path.lexists(path) and (
        os.path.islink(path) or not os.path.isfile(path)
    ):
        raise RuntimeError(f"Refusing unsafe device-pairing restart marker: {path}")
    return path


def _mark_pairing_broker_restart() -> None:
    # Record intent before writing configuration so failures remain retryable.
    write_text_atomic(_pairing_broker_restart_path(), "pending\n", mode=0o600)


def _reconcile_pairing_broker() -> None:
    pending_path = _pairing_broker_restart_path()
    pending = os.path.isfile(pending_path)
    if pending:
        run("systemctl daemon-reload")
    enabled = run(
        f"systemctl is-enabled {DEVICE_PAIRING_SERVICE_NAME}.service",
        check=False,
    )
    if enabled.returncode != 0:
        run(f"systemctl enable {DEVICE_PAIRING_SERVICE_NAME}.service")
    if pending:
        run(f"systemctl restart {DEVICE_PAIRING_SERVICE_NAME}.service")
        remove_file_durable(pending_path)
    else:
        active = run(
            f"systemctl is-active {DEVICE_PAIRING_SERVICE_NAME}.service",
            check=False,
        )
        if active.returncode != 0:
            run(f"systemctl start {DEVICE_PAIRING_SERVICE_NAME}.service")


def _has_remote_t3_clients(config: SetupConfig) -> bool:
    return any(
        not ipaddress.ip_network(source, strict=False).is_loopback
        for source in config.effective_web_interface_sources()
    )


def _configure_device_pairing(
    config: SetupConfig,
    home: str,
    t3_cli_wrapper: str,
    host: str,
    t3_port: int,
) -> None:
    t3_state_dir = os.path.join(home, ".t3")
    if os.path.lexists(t3_state_dir) and (
        os.path.islink(t3_state_dir) or not os.path.isdir(t3_state_dir)
    ):
        raise RuntimeError(
            f"Refusing unsafe T3 Connect state directory: {t3_state_dir}"
        )
    from common.godot_web_steps import discover_local_web_identities, identities_for_config, validate_web_identities
    from web.web_steps import install_nginx

    install_nginx(config)
    if not install_package("qrencode", "qrencode", "apt-get install -y -qq qrencode"):
        print("  ⚠ T3 Code pairing links will have no QR code")
    identities = validate_web_identities([
        *identities_for_config(config.host, config.system_hostname), *discover_local_web_identities(),
    ])
    os.makedirs(t3_state_dir, mode=0o700, exist_ok=True)
    os.chmod(t3_state_dir, 0o700)
    account = pwd.getpwnam(config.username)
    os.chown(t3_state_dir, account.pw_uid, account.pw_gid)
    auth_changed, previous_auth = _install_pairing_auth_file()
    web_account = pwd.getpwnam("www-data")
    server_url, _default_base_url = _t3_pairing_urls(config.host, host, t3_port)
    existing_https_port = _existing_pairing_t3_https_port()

    providers = {
        "version": 1,
        "providers": {
            "t3code": {
                "label": "T3 Code",
                "command": [
                    "/usr/bin/python3",
                    T3_ADMIN_PAIR_SCRIPT,
                    "--t3-binary",
                    t3_cli_wrapper,
                    "--base-dir",
                    t3_state_dir,
                    "--server-url",
                    server_url,
                    "--label",
                    "basaltwater device enrollment",
                    "--json",
                ],
                "base_url_flag": "--base-url",
                "url_field": "pairUrl",
                "expires_field": "expiresAt",
                "public_port": t3_port,
                "identities": identities,
                "host_only": not _has_remote_t3_clients(config),
            }
        },
    }
    if existing_https_port is not None:
        providers["providers"]["t3code"]["https_public_port"] = existing_https_port
    providers_content = json.dumps(providers, indent=2, sort_keys=True) + "\n"
    _write_text_if_changed(
        DEVICE_PAIRING_PROVIDERS_FILE, providers_content, 0o640,
        before_change=_mark_pairing_broker_restart,
    )
    os.chown(DEVICE_PAIRING_PROVIDERS_FILE, 0, web_account.pw_gid)

    # The broker keeps the imported templates in memory until it restarts.
    broker_revision = hashlib.sha256()
    for path in (DEVICE_PAIRING_SOURCE, DEVICE_PAIRING_TEMPLATES_SOURCE):
        validate_filesystem_path(path, must_exist=True)
        with open(path, "rb") as source_file:
            broker_revision.update(hashlib.file_digest(source_file, "sha256").digest())
    service_content = f"""# Pairing broker revision {broker_revision.hexdigest()}
[Unit]
Description=basaltwater protected device-pairing broker
After=network-online.target nginx.service
Wants=network-online.target

[Service]
Type=simple
User={config.username}
Group=www-data
RuntimeDirectory=basaltwater-device-pairing
RuntimeDirectoryMode=0750
UMask=0007
Environment=HOME={home}
Environment=T3CODE_PORT={t3_port}
ExecStart=/usr/bin/python3 {DEVICE_PAIRING_SCRIPT} --config {DEVICE_PAIRING_PROVIDERS_FILE} --socket {DEVICE_PAIRING_SOCKET}
Restart=on-failure
RestartSec=5
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ProtectHome=read-only
ReadWritePaths={t3_state_dir}
RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6
StandardOutput=null
StandardError=journal

[Install]
WantedBy=multi-user.target
"""
    _write_text_if_changed(
        DEVICE_PAIRING_SERVICE_FILE, service_content, 0o644,
        before_change=_mark_pairing_broker_restart,
    )
    _reconcile_pairing_broker()

    _install_pairing_nginx(_pairing_nginx_config(host, config.device_pairing_port), auth_changed, previous_auth)


def _pairing_nginx_config(host: str, port: int) -> str:
    return f"""# Managed by basaltwater device pairing
limit_req_zone $binary_remote_addr zone=basaltwater_device_pairing_auth:10m rate=5r/m;

map $status $basaltwater_device_pairing_auth_failure {{
    default 0;
    401 1;
}}

map $realip_remote_addr $basaltwater_device_pairing_gateway_request {{
    default 0;
    127.0.0.1 1;
    ::1 1;
}}

map "$basaltwater_device_pairing_gateway_request:$http_x_forwarded_proto" $basaltwater_device_pairing_public_proto {{
    default $scheme;
    "1:https" https;
}}

map "$basaltwater_device_pairing_gateway_request:$http_x_forwarded_host" $basaltwater_device_pairing_public_host {{
    default $host;
    ~^1:(?<basaltwater_device_pairing_forwarded_host>.+)$ $basaltwater_device_pairing_forwarded_host;
}}

log_format basaltwater_device_pairing_auth '$remote_addr [$time_local] basaltwater-auth-failure';

server {{
    listen {_nginx_listen_address(host, port)};
    server_name _;
    set_real_ip_from 127.0.0.1;
    set_real_ip_from ::1;
    real_ip_header X-Forwarded-For;
    real_ip_recursive on;
    access_log {DEVICE_PAIRING_AUTH_FAILURE_LOG} basaltwater_device_pairing_auth
        if=$basaltwater_device_pairing_auth_failure;

    auth_basic "Device pairing";
    auth_basic_user_file {DEVICE_PAIRING_AUTH_FILE};
    client_max_body_size 4k;

    location / {{
        limit_req zone=basaltwater_device_pairing_auth burst=5 nodelay;
        limit_req_status 429;
        proxy_pass http://unix:{DEVICE_PAIRING_SOCKET}:/;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Host $basaltwater_device_pairing_public_host;
        proxy_set_header X-Forwarded-Proto $basaltwater_device_pairing_public_proto;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header Authorization "";
        proxy_connect_timeout 5s;
        proxy_read_timeout 35s;
        proxy_send_timeout 35s;
    }}
}}
"""


def _install_pairing_nginx(nginx_content: str, auth_changed: bool, previous_auth: bytes | None) -> None:
    previous_nginx_content = None
    if os.path.lexists(DEVICE_PAIRING_NGINX_SITE):
        if os.path.islink(DEVICE_PAIRING_NGINX_SITE) or not os.path.isfile(
            DEVICE_PAIRING_NGINX_SITE
        ):
            raise RuntimeError(
                f"Refusing unmanaged Nginx pairing site: {DEVICE_PAIRING_NGINX_SITE}"
            )
        with open(DEVICE_PAIRING_NGINX_SITE, encoding="utf-8") as file_obj:
            previous_nginx_content = file_obj.read()
    nginx_changed = previous_nginx_content != nginx_content
    if nginx_changed:
        write_text_atomic(DEVICE_PAIRING_NGINX_SITE, nginx_content, mode=0o644)
    link_created = False
    if not os.path.islink(DEVICE_PAIRING_NGINX_LINK):
        if os.path.lexists(DEVICE_PAIRING_NGINX_LINK):
            raise RuntimeError(
                f"Refusing unmanaged Nginx pairing site: {DEVICE_PAIRING_NGINX_LINK}"
            )
        os.symlink(DEVICE_PAIRING_NGINX_SITE, DEVICE_PAIRING_NGINX_LINK)
        nginx_changed = True
        link_created = True
    try:
        validation = run("nginx -t", check=False, capture_output=True)
        if validation.returncode != 0:
            raise RuntimeError("Nginx rejected the device-pairing configuration")
        if nginx_changed or auth_changed:
            run("systemctl reload nginx")
    except Exception:
        if previous_nginx_content is None:
            if os.path.exists(DEVICE_PAIRING_NGINX_SITE):
                os.remove(DEVICE_PAIRING_NGINX_SITE)
        else:
            write_text_atomic(
                DEVICE_PAIRING_NGINX_SITE,
                previous_nginx_content,
                mode=0o644,
            )
        if link_created and os.path.islink(DEVICE_PAIRING_NGINX_LINK):
            os.unlink(DEVICE_PAIRING_NGINX_LINK)
        if auth_changed:
            _restore_pairing_auth_file(previous_auth)
        raise
    configure_nginx_auth_failure_ban(
        "device-pairing",
        DEVICE_PAIRING_AUTH_FAILURE_LOG,
    )


def _remove_device_pairing() -> None:
    if os.path.islink(DEVICE_PAIRING_CONFIG_DIR):
        raise RuntimeError(
            f"Refusing unsafe device-pairing config path: {DEVICE_PAIRING_CONFIG_DIR}"
        )
    if os.path.exists(DEVICE_PAIRING_SERVICE_FILE):
        run(f"systemctl disable --now {DEVICE_PAIRING_SERVICE_NAME}.service")
        os.remove(DEVICE_PAIRING_SERVICE_FILE)
        run("systemctl daemon-reload")
    link_target = None
    link_content = None
    link_mode = 0o644
    if os.path.lexists(DEVICE_PAIRING_NGINX_LINK):
        if os.path.islink(DEVICE_PAIRING_NGINX_LINK):
            link_target = os.readlink(DEVICE_PAIRING_NGINX_LINK)
        else:
            with open(DEVICE_PAIRING_NGINX_LINK, "rb") as file_obj:
                link_content = file_obj.read()
            link_mode = os.stat(DEVICE_PAIRING_NGINX_LINK).st_mode & 0o777
        os.remove(DEVICE_PAIRING_NGINX_LINK)
    nginx_changed = (
        link_target is not None
        or link_content is not None
        or os.path.lexists(DEVICE_PAIRING_NGINX_SITE)
    )
    try:
        if nginx_changed and shutil.which("nginx"):
            validation = run("nginx -t", check=False, capture_output=True)
            if validation.returncode != 0:
                raise RuntimeError("Nginx configuration is invalid after removing device pairing")
            run("systemctl reload nginx")
    except Exception:
        # Retain the on-disk removal signal so a retry must reload Nginx too.
        if link_target is not None:
            os.symlink(link_target, DEVICE_PAIRING_NGINX_LINK)
        elif link_content is not None:
            write_bytes_atomic(DEVICE_PAIRING_NGINX_LINK, link_content, mode=link_mode)
        raise
    for path in (
        DEVICE_PAIRING_NGINX_SITE,
        DEVICE_PAIRING_PROVIDERS_FILE,
        DEVICE_PAIRING_AUTH_FILE,
        _pairing_broker_restart_path(),
    ):
        if os.path.lexists(path):
            os.remove(path)
    if os.path.isdir(DEVICE_PAIRING_CONFIG_DIR):
        try:
            os.rmdir(DEVICE_PAIRING_CONFIG_DIR)
        except OSError:
            pass
    remove_nginx_auth_failure_ban("device-pairing")


def _remove_connect_restart_units(state_dir: str | None = None) -> None:
    """Retire the legacy portal bridge without changing native Connect state."""
    if os.geteuid() != 0:
        return
    if state_dir is not None and os.path.lexists(state_dir) and (
        os.path.islink(state_dir) or not os.path.isdir(state_dir)
    ):
        raise RuntimeError(f"Refusing unsafe T3 Connect state directory: {state_dir}")
    changed = False
    for unit_name, unit_path in (
        (T3_CONNECT_RESTART_PATH_UNIT, T3_CONNECT_RESTART_PATH_FILE),
        (T3_CONNECT_RESTART_SERVICE_UNIT, T3_CONNECT_RESTART_SERVICE_FILE),
    ):
        if os.path.lexists(unit_path):
            if os.path.islink(unit_path):
                raise RuntimeError(f"Refusing symlinked managed unit: {unit_path}")
            run(f"systemctl disable --now {unit_name}")
            os.remove(unit_path)
            changed = True
    if state_dir is not None:
        request_path = os.path.join(state_dir, "basaltwater-connect-restart")
        if os.path.lexists(request_path):
            if os.path.islink(request_path) or not os.path.isfile(request_path):
                raise RuntimeError(
                    f"Refusing unsafe T3 Connect restart request: {request_path}"
                )
            os.remove(request_path)
    if changed:
        run("systemctl daemon-reload")


def _configure_t3_https(
    config: SetupConfig,
    port: int,
    pairing_port: int | None,
) -> dict[str, tuple[str, int]]:
    """Publish T3 web and pairing pages through the shared internal HTTPS gateway."""

    if os.geteuid() != 0 or not os.path.isfile(
        "/opt/basaltwater/common/service_tools/basaltwater_web.py"
    ):
        if _has_remote_t3_clients(config) and _is_loopback(config.web_interface_host or "127.0.0.1"):
            raise RuntimeError("T3 LAN access requires the managed HTTPS gateway. Run the full VM setup as root.")
        return {}

    from common.godot_web_steps import configure_internal_web_host, identities_for_config

    routes = [("t3code", port, "50m", f"{T3_SERVICE_NAME}.service")]
    if pairing_port is not None:
        routes.append(("t3code-pairing", pairing_port, None, None))
    sources = config.effective_web_interface_sources()
    configure_internal_web_host(
        identities_for_config(config.host, config.system_hostname),
        [config.username],
        config.effective_access_sources(),
        configure_static_site=True,
        install_utility=True,
        route_access_sources=dict.fromkeys(("t3code", "t3code-pairing"), sources),
        upstream_access_sources={target_port: sources for _, target_port, _, _ in routes},
    )
    utility = "/usr/local/bin/basaltwater-web"
    endpoints: dict[str, tuple[str, int]] = {}
    for name, target_port, max_body_size, user_unit in routes:
        candidates = _t3_loopback_candidates(config.web_interface_host or "127.0.0.1")
        target_host = candidates[0]
        if len(candidates) > 1:
            # T3 and nginx can resolve localhost to different address families.
            target_host = _t3_local_endpoint_host(
                "localhost", target_port, require_ok=False,
            )
            if target_host is None:
                raise RuntimeError(f"No literal loopback listener found for {name}:{target_port}")
        body_size_argument = (
            " --max-body-size " + shlex.quote(max_body_size)
            if max_body_size is not None
            else ""
        )
        unit_argument = (
            " --user-unit " + shlex.quote(user_unit)
            if user_unit is not None
            else ""
        )
        result = run(
            "SUDO_USER="
            + shlex.quote(config.username)
            + " "
            + shlex.quote(utility)
            + " forward add "
            + shlex.quote(name)
            + " --listen auto --to "
            + shlex.quote(f"{_url_host(target_host)}:{target_port}")
            + body_size_argument
            + unit_argument
            + (" --client" if _has_remote_t3_clients(config) else "")
            + " --lock-timeout 300 --json",
            check=False,
            capture_output=True,
        )
        if result.returncode != 0:
            detail = command_error(result, "HTTPS forward failed")
            raise RuntimeError(f"Could not configure HTTPS T3 endpoint: {detail}")
        try:
            payload = json.loads(result.stdout)
            url = payload.get("url")
            listen = payload.get("listen")
        except (TypeError, ValueError):
            url = None
            listen = None
        if (
            not isinstance(url, str)
            or not url.startswith("https://")
            or not isinstance(listen, int)
            or not 1024 <= listen <= 65535
        ):
            raise RuntimeError("HTTPS gateway returned an invalid T3 endpoint")
        endpoints[name] = (url, listen)
    return endpoints


def _set_pairing_t3_https_port(https_port: int) -> None:
    """Set the public HTTPS port used by links issued from the pairing portal."""

    if (
        not isinstance(https_port, int)
        or isinstance(https_port, bool)
        or not 1024 <= https_port <= 65535
    ):
        raise ValueError("T3 Code HTTPS port must be between 1024 and 65535")
    if os.path.islink(DEVICE_PAIRING_PROVIDERS_FILE):
        raise RuntimeError(
            f"Refusing symlinked device-pairing provider configuration: "
            f"{DEVICE_PAIRING_PROVIDERS_FILE}"
        )
    with open(DEVICE_PAIRING_PROVIDERS_FILE, encoding="utf-8") as file_obj:
        providers = json.load(file_obj)
    if not isinstance(providers, dict) or not isinstance(providers.get("providers"), dict):
        raise RuntimeError("Invalid device-pairing provider configuration")
    t3_provider = providers["providers"].get("t3code")
    if not isinstance(t3_provider, dict):
        raise RuntimeError("T3 Code pairing provider is missing")
    if t3_provider.get("https_public_port") == https_port:
        if os.path.isfile(_pairing_broker_restart_path()):
            _reconcile_pairing_broker()
        return
    t3_provider["https_public_port"] = https_port
    _write_text_if_changed(
        DEVICE_PAIRING_PROVIDERS_FILE,
        json.dumps(providers, indent=2, sort_keys=True) + "\n",
        0o640,
        before_change=_mark_pairing_broker_restart,
    )
    web_account = pwd.getpwnam("www-data")
    os.chown(DEVICE_PAIRING_PROVIDERS_FILE, 0, web_account.pw_gid)
    os.chmod(DEVICE_PAIRING_PROVIDERS_FILE, 0o640)
    _reconcile_pairing_broker()


def _remove_t3_https(config: SetupConfig, *, pairing_only: bool = False) -> None:
    utility = "/usr/local/bin/basaltwater-web"
    if not os.path.exists(utility):
        return
    command = "SUDO_USER=" + shlex.quote(config.username) + " " + shlex.quote(utility)
    result = run(command + " forward list --json", capture_output=True)
    try:
        payload = json.loads(result.stdout)
        forwards = payload.get("forwards") if isinstance(payload, dict) else None
        if not isinstance(forwards, list) or any(
            not isinstance(route, dict) or not isinstance(route.get("name"), str)
            for route in forwards
        ):
            raise ValueError("Invalid forward list")
    except (TypeError, ValueError) as exc:
        raise RuntimeError("HTTPS gateway returned an invalid forward list") from exc
    existing_names = {route["name"] for route in forwards}
    names = ("t3code-pairing",) if pairing_only else ("t3code-pairing", "t3code")
    for name in names:
        if name not in existing_names:
            continue
        run(
            command
            + " forward remove "
            + shlex.quote(name)
            + " --json",
            capture_output=True,
        )


def remove_device_pairing(config: SetupConfig) -> None:
    """Remove managed enrollment without installing or restarting T3 Code."""

    if is_dry_run():
        print("  [DRY-RUN] Would remove the managed device-pairing portal and credentials")
        return

    home = get_user_home(config.username)
    _remove_device_pairing()
    _remove_connect_restart_units(os.path.join(home, ".t3"))
    _remove_t3_https(config, pairing_only=True)


def disable_t3code_web(config: SetupConfig) -> None:
    """Deactivate the managed T3 service and its ingress, preserving T3 data."""

    if is_dry_run():
        print("  [DRY-RUN] Would close T3 Code ingress and stop its managed user service")
        return

    home = get_user_home(config.username)
    _remove_t3_https(config)
    _configure_firewall(config, config.web_interface_port, "127.0.0.1")
    _remove_device_pairing()
    _remove_connect_restart_units(os.path.join(home, ".t3"))
    if not all(
        os.path.isfile(path) and not os.path.islink(path)
        for path in (_t3_service_drop_in(home), _t3_service_file(home))
    ):
        return
    if not can_manage_system_services(config.machine_type):
        raise RuntimeError("Could not disable T3 Code without a systemd service manager")
    account = pwd.getpwnam(config.username)
    with _t3_reconciliation_path(home, account.pw_uid, account.pw_gid):
        _ensure_user_manager(config.username, account.pw_uid, enable_linger=False)
        result = _user_systemctl(config.username, account.pw_uid, "disable", "--now", T3_SERVICE_NAME)
        if result.returncode != 0:
            detail = _t3_command_failure_detail(result)
            raise RuntimeError(f"Could not disable the T3 Code user service:\n{detail}")


def install_t3code_web(config: SetupConfig) -> None:
    """Install a boot-persistent T3 Code headless service for direct pairing."""

    host = validate_t3_bind_host(config.web_interface_host or "127.0.0.1")
    if is_dry_run():
        print("  [DRY-RUN] Would install the T3 Code headless web service")
        return

    home = get_user_home(config.username)
    account = pwd.getpwnam(config.username)
    port = config.web_interface_port
    workspace = _workspace(config, home)
    t3_v2_database(managed_debian_t3_base(Path(home)), uid=account.pw_uid, allow_symlinks=True)
    _require_t3_service_environment(config.username, home, host, port)
    opencode_path = None
    if config.install_opencode:
        opencode_path = _tool_path(config, "opencode")
        if not opencode_path:
            raise RuntimeError("T3 Code needs the selected OpenCode executable in the target user's PATH")
    # A first provider scan can start during service setup. Publish the
    # selected bundles before discovery and before changing a running service.
    _ensure_t3_agent_skill(config)
    _configure_firewall(config, port, host)

    os.makedirs(workspace, mode=0o755, exist_ok=True)
    os.makedirs(os.path.join(home, ".local", "bin"), mode=0o755, exist_ok=True)
    _install_t3_service(
        home,
        config.username,
        account.pw_uid,
        account.pw_gid,
        workspace,
        host,
        port,
        # A selected T3 Code interface is reconciled on every setup run so
        # infrequently used VMs receive upstream service updates as well.
        refresh=True,
        opencode_path=opencode_path,
    )
    pair_wrapper = os.path.join(home, ".local", "bin", "t3code-pair")
    t3_cli_wrapper = os.path.join(
        home, ".local", "bin", "basaltwater-t3code-pairing-provider"
    )
    if os.path.islink(T3_ADMIN_PAIR_SCRIPT) or not os.path.isfile(T3_ADMIN_PAIR_SCRIPT):
        raise RuntimeError(f"T3 administrative pairing helper is missing: {T3_ADMIN_PAIR_SCRIPT}")
    os.chmod(T3_ADMIN_PAIR_SCRIPT, 0o755)
    _write_passthrough_wrapper(t3_cli_wrapper, home)
    server_url, base_url = _t3_pairing_urls(config.host, host, port)
    _write_admin_pair_wrapper(
        pair_wrapper,
        home,
        workspace,
        t3_cli_wrapper,
        server_url,
        base_url,
    )
    os.chown(pair_wrapper, account.pw_uid, account.pw_gid)
    os.chown(t3_cli_wrapper, account.pw_uid, account.pw_gid)
    _install_t3_cli_launcher(home, account.pw_uid, account.pw_gid)
    os.chown(workspace, account.pw_uid, account.pw_gid)

    if config.device_pairing_providers:
        _configure_device_pairing(config, home, t3_cli_wrapper, host, port)
    _remove_connect_restart_units(os.path.join(home, ".t3"))
    if not config.device_pairing_providers:
        _remove_device_pairing()
        _remove_t3_https(config, pairing_only=config.publish_t3_https)

    https_endpoints = {}
    if config.publish_t3_https:
        pairing_port = config.device_pairing_port if config.device_pairing_providers else None
        https_endpoints = _configure_t3_https(config, port, pairing_port)
    if https_endpoints:
        t3_https = https_endpoints.get("t3code")
        if t3_https is None or (
            config.device_pairing_providers and "t3code-pairing" not in https_endpoints
        ):
            raise RuntimeError("HTTPS gateway returned incomplete T3 Code endpoints")
        _write_admin_pair_wrapper(
            pair_wrapper, home, workspace, t3_cli_wrapper, server_url, t3_https[0],
        )
        os.chown(pair_wrapper, account.pw_uid, account.pw_gid)
        if config.device_pairing_providers:
            _set_pairing_t3_https_port(t3_https[1])
    print(f"  T3 Code web service listening on {host}:{port}")
    for name, label in (
        ("t3code", "T3 Code HTTPS endpoint"),
        ("t3code-pairing", "T3 Code pairing HTTPS endpoint"),
    ):
        endpoint = https_endpoints.get(name)
        if endpoint is not None:
            print(f"  {label}: {endpoint[0]}")
            if name == "t3code-pairing" and _has_remote_t3_clients(config):
                print(f"  T3 Code app pairing: {endpoint[0].rstrip('/')}/devices")
    if https_endpoints:
        print(
            "  T3 Code HTTP compatibility: "
            f"port {port} ({host}); use the printed HTTPS endpoint"
        )
    print("  Readiness check: basaltw agent doctor --capability t3code")
    if config.device_pairing_providers:
        print(
            "  Protected device enrollment HTTP compatibility: "
            f"port {config.device_pairing_port} ({host}); use the printed HTTPS endpoint"
        )
    if not _has_remote_t3_clients(config):
        print("  Host-only T3 access. Add --web-interface-lan for the VM's private LAN "
              "or --web-interface-source CLIENT_IP_OR_CIDR for selected clients.")
    if config.t3_panel_pairing:
        print("  Enroll devices from Agents → T3 Code → Pair a device in the HTTPS Basaltwater panel")
    elif not config.device_pairing_providers:
        print(
            "  Pairing is required: run 'basaltw agent web pair HOST USER' "
            "from the control system"
        )
    print(
        "  Use the full one-time pairing URL; the bare web address intentionally "
        "shows a pairing-key form"
    )
    if config.install_gh:
        print(
            "  GitHub authentication is server-side; use 'gh auth status' as the "
            "target user and keep repository URLs on HTTPS"
        )


__all__ = ["disable_t3code_web", "install_t3code_web", "remove_device_pairing"]

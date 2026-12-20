"""Readiness and explicit repair for the managed T3 Code user service."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from lib.agent_probe import AGENT_SYSTEM_PATH as _UPDATE_SYSTEM_PATH
from lib.agent_probe import run_check as _run_check, tool_path as _tool_path, tool_version as _tool_version
from lib.agent_skill_bundles import SKILL_AGENT_TOOLS, browser_workflow_skills, managed_agent_skill_ready, skill_catalogs
from lib.local_http import open_loopback
from lib.t3code_connect import inspect_t3_connect
from lib.t3code_logs import repeated_sleep_denials
from lib.t3code_runtime import (
    has_t3_active_runtime_contract,
    inspect_t3_service_environment,
    is_t3_standalone_binary,
    is_t3_service_version,
    read_t3_running_version,
    t3_native_probe_command,
    t3_service_environment_probe_command,
    t3_version_binary,
    t3_version_root,
)
from lib.t3code_state import T3_USER_UNIT_RELATIVE, managed_debian_t3_base, t3_v2_database
from lib.types import JSONDict
from lib.validation import validate_network_ip


T3_STARTUP_WAIT_SECONDS = 30 * 60
_T3_STARTUP_STABLE_CHECKS = 3
_T3_STARTUP_PROGRESS_SECONDS = 30
_T3_SERVICE_NAME = T3_USER_UNIT_RELATIVE.name
_T3_RUNTIME_RELATIVE = os.path.join(
    ".t3", "runtime"
)
_T3_DEFAULT_PORT = 3773
_T3_NATIVE_PACKAGES = ("node-pty", "msgpackr-extract")


def t3_readiness_expected(home: str) -> bool:
    """Return whether this home contains a managed T3 installation."""
    return any(
        os.path.exists(path)
        for path in (
            os.path.join(home, _T3_RUNTIME_RELATIVE),
            os.path.join(home, T3_USER_UNIT_RELATIVE),
        )
    )


def _t3_environment(home: str) -> dict[str, str]:
    environment = os.environ.copy()
    environment.update(
        {
            "HOME": home,
            "GH_CONFIG_DIR": os.path.join(home, ".config", "gh"),
            "PATH": os.pathsep.join(
                (
                    os.path.join(home, ".opencode", "bin"),
                    os.path.join(home, ".local", "bin"),
                    _UPDATE_SYSTEM_PATH,
                )
            ),
        }
    )
    return environment


def _t3_port(drop_in: str) -> int | None:
    try:
        with open(drop_in, encoding="utf-8") as file_obj:
            match = re.search(r"T3CODE_PORT=(\d+)", file_obj.read())
    except OSError:
        match = None
    if match is None:
        return _T3_DEFAULT_PORT
    try:
        port = int(match.group(1))
    except ValueError:
        return None
    return port if 1 <= port <= 65535 else None


def _t3_host(drop_in: str) -> str:
    """Read the managed bind host, defaulting older installations to IPv4."""
    try:
        with open(drop_in, encoding="utf-8") as file_obj:
            match = re.search(r"^Environment=T3CODE_HOST=(.*)$", file_obj.read(), re.MULTILINE)
    except OSError:
        match = None
    return match.group(1) if match else "127.0.0.1"


def _t3_active_binary(home: str) -> str | None:
    runtime = os.path.join(home, _T3_RUNTIME_RELATIVE)
    state_file = os.path.join(runtime, "service-state.json")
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
        runtime,
        "versions",
        version,
    )
    return t3_version_binary(version_root)


def _t3_node_binary(drop_in: str) -> str | None:
    try:
        with open(drop_in, encoding="utf-8") as file_obj:
            match = re.search(r"^Environment=PATH=(.+)$", file_obj.read(), re.MULTILINE)
    except OSError:
        return None
    if match is None:
        return None
    for directory in match.group(1).split(os.pathsep):
        if not os.path.isabs(directory):
            continue
        node = os.path.join(directory, "node")
        if os.path.isfile(node) and os.access(node, os.X_OK):
            return node
    return None


def _t3_native_runtime_healthy(
    node: str | None,
    binary: str | None,
    environment: dict[str, str],
) -> bool:
    command = t3_native_probe_command(binary, node)
    if command is None:
        return False
    return _run_check(
        command,
        environment=environment,
    ).returncode == 0


def _repair_t3_native_runtime(
    node: str,
    binary: str,
    environment: dict[str, str],
) -> bool:
    if is_t3_standalone_binary(binary):
        return False
    version_root = t3_version_root(binary)
    npm = os.path.join(os.path.dirname(node), "npm")
    if (
        version_root is None
        or not os.path.isfile(npm)
        or not os.access(npm, os.X_OK)
    ):
        return False
    repair_environment = environment.copy()
    for key in list(repair_environment):
        if key.lower() in {
            "npm_config_allow_scripts",
            "npm_config_dangerously_allow_all_scripts",
        }:
            repair_environment.pop(key, None)
    repair_environment.update(
        {
            "PATH": os.pathsep.join(
                (os.path.dirname(node), environment.get("PATH", _UPDATE_SYSTEM_PATH))
            ),
            "CC": "gcc",
            "CXX": "g++",
            "npm_config_foreground_scripts": "true",
            "npm_config_strict_allow_scripts": "false",
        }
    )
    with _temporary_t3_npm_config() as npm_config:
        repair_environment["NPM_CONFIG_USERCONFIG"] = npm_config
        result = _run_check(
            [
                npm,
                "rebuild",
                "--foreground-scripts",
                "--prefix",
                version_root,
                *_T3_NATIVE_PACKAGES,
            ],
            environment=repair_environment,
            cwd=version_root,
            timeout=300,
        )
    return result.returncode == 0 and _t3_native_runtime_healthy(
        node,
        binary,
        environment,
    )


def _t3_service_environment_ready(
    home: str, binary: str | None, node: str | None, host: str, port: int | None,
) -> tuple[bool, str]:
    """Detect persisted bind conflicts without exposing or changing owner settings."""
    def probe(base_dir: str) -> subprocess.CompletedProcess[str] | None:
        command = t3_service_environment_probe_command(binary, node, base_dir, host, port)
        return _run_check(command) if command is not None else None

    return inspect_t3_service_environment(home, probe)


@contextmanager
def _temporary_t3_npm_config() -> Iterator[str]:
    """Yield a private npm 12 allowlist without changing the user's npmrc."""

    descriptor, path = tempfile.mkstemp(prefix=".basaltwater-t3-npmrc-")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as file_obj:
            file_obj.write(f"allow-scripts={','.join(_T3_NATIVE_PACKAGES)}\n")
        os.chmod(path, 0o600)
        yield path
    finally:
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass


def _t3_local_probe_hosts(host: str) -> tuple[str, ...]:
    if host.lower() == "localhost":
        return ("127.0.0.1", "::1")
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    try:
        local_host = validate_network_ip(host, name="T3 Code bind address")
    except ValueError:
        return ()
    # Match setup's wildcard mapping. Both HTTP helpers enforce literal loopback.
    return ({"0.0.0.0": "127.0.0.1", "::": "::1"}.get(local_host, local_host),)


def _t3_endpoint_reachable(
    port: int | None, *, host: str = "127.0.0.1", timeout: float = 5,
) -> bool:
    import urllib.error

    if port is None:
        return False
    deadline = time.monotonic() + timeout
    for index, local_host in enumerate(_t3_local_probe_hosts(host)):
        # Both localhost families share the caller's remaining probe budget.
        remaining = timeout if index == 0 else deadline - time.monotonic()
        if remaining <= 0:
            break
        url_host = f"[{local_host}]" if ":" in local_host else local_host
        try:
            with open_loopback(f"http://{url_host}:{port}/", timeout=remaining) as response:
                if response.status == 200:
                    return True
        except (OSError, urllib.error.URLError, TimeoutError, ValueError):
            pass
    return False


def _t3_running_version(host: str, port: int) -> str | None:
    for local_host in _t3_local_probe_hosts(host):
        if version := read_t3_running_version(local_host, port):
            return version
    return None


def _t3_service_enabled(environment: dict[str, str]) -> bool:
    """Return whether the managed user unit is persistently enabled."""
    result = _run_check(
        ["systemctl", "--user", "is-enabled", _T3_SERVICE_NAME],
        environment=environment,
    )
    return result.returncode == 0 and (result.stdout or "").strip() == "enabled"


def _t3_agent_skills_ready(home: str, catalogs: tuple[str, ...] = (".agents",)) -> bool:
    """Verify every workflow skill selected by the managed T3 setup."""
    from common.t3code_steps import (
        T3_AGENT_SKILL_NAMES,
        T3_BROWSER_AGENT_SKILL_NAMES,
    )

    try:
        owner_uid = os.stat(home).st_uid
    except OSError:
        return False
    core_ready = all(
        managed_agent_skill_ready(
            os.path.join(home, catalog, "skills", skill_name, "SKILL.md"),
            owner_uid,
        )
        for catalog in catalogs
        for skill_name in T3_AGENT_SKILL_NAMES
    )
    browser_skills = [
        browser_workflow_skills(home, owner_uid, catalog=catalog)
        for catalog in catalogs
    ]
    return bool(
        core_ready
        and catalogs
        and all(
            len(skills) == 1 and skills[0] in T3_BROWSER_AGENT_SKILL_NAMES
            for skills in browser_skills
        )
    )


def _wait_for_t3_startup(
    port: int | None,
    environment: dict[str, str],
    *,
    host: str = "127.0.0.1",
) -> tuple[bool, bool, str]:
    """Observe stable readiness in one invocation within a wall-clock budget."""
    started = time.monotonic()
    deadline = started + T3_STARTUP_WAIT_SECONDS
    next_progress = started + _T3_STARTUP_PROGRESS_SECONDS
    stable_checks = 0
    stable_invocation = None
    active = endpoint = False
    failure = f"T3 Code did not reach stable readiness within {T3_STARTUP_WAIT_SECONDS} seconds"

    def service_state() -> dict[str, str]:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return {}
        result = _run_check(
            ["systemctl", "--user", "show", _T3_SERVICE_NAME,
             "--property=ActiveState,InvocationID,LoadState"],
            environment=environment,
            timeout=min(15, remaining),
        )
        if result.returncode != 0:
            return {}
        return dict(line.split("=", 1) for line in (result.stdout or "").splitlines() if "=" in line)

    while time.monotonic() < deadline:
        state = service_state()
        active = state.get("ActiveState") == "active"
        endpoint = False
        if state.get("ActiveState") == "failed" or state.get("LoadState") == "not-found":
            failure = "T3 Code startup failed: systemd reports a failed or missing service"
            break
        remaining = deadline - time.monotonic()
        if active and remaining > 0:
            endpoint = _t3_endpoint_reachable(port, host=host, timeout=min(5, remaining))
        invocation = state.get("InvocationID", "")
        if active and endpoint and re.fullmatch(r"[0-9a-fA-F]{32}", invocation):
            # The endpoint may have answered just as the process exited.
            # Re-read systemd before accepting this observation.
            confirmed = service_state()
            if confirmed.get("ActiveState") == "failed":
                active = False
                failure = "T3 Code startup failed: systemd reports a failed service"
                break
            if (confirmed.get("ActiveState") == "active"
                    and confirmed.get("InvocationID", "").lower() == invocation.lower()):
                invocation = invocation.lower()
                stable_checks = stable_checks + 1 if invocation == stable_invocation else 1
                stable_invocation = invocation
                if stable_checks >= _T3_STARTUP_STABLE_CHECKS and time.monotonic() < deadline:
                    return True, True, ""
            else:
                stable_checks = 0
        else:
            stable_checks = 0
        now = time.monotonic()
        if now >= next_progress:
            print(
                f"Waiting for T3 Code startup ({int(now - started)}s; database migration may take several minutes)",
                file=sys.stderr, flush=True,
            )
            next_progress = now + _T3_STARTUP_PROGRESS_SECONDS
        if now < deadline:
            time.sleep(min(1, deadline - now))
    return active, endpoint, failure


def inspect_t3code(
    home: str | None = None,
    *,
    wait_for_startup: bool = False,
    check_connect: bool = False,
) -> JSONDict:
    """Check T3 readiness without applying repairs."""
    return _check_t3code(home, fix=False, wait_for_startup=wait_for_startup, check_connect=check_connect)


def repair_t3code(
    home: str | None = None,
    *,
    wait_for_startup: bool = False,
    check_connect: bool = False,
) -> JSONDict:
    """Apply managed T3 repairs where possible and report readiness."""
    return _check_t3code(home, fix=True, wait_for_startup=wait_for_startup, check_connect=check_connect)


def _check_t3code(
    home: str | None,
    *,
    fix: bool,
    wait_for_startup: bool,
    check_connect: bool,
) -> JSONDict:
    """Verify the managed T3 service, Git integration, and user onboarding."""

    user_home = os.path.abspath(home or os.path.expanduser("~"))
    user_bus_environment = os.environ.copy()
    user_bus_environment.setdefault("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    user_bus_environment.setdefault(
        "DBUS_SESSION_BUS_ADDRESS",
        f"unix:path=/run/user/{os.getuid()}/bus",
    )
    t3_binary = _t3_active_binary(user_home)
    wrapper = os.path.join(
        user_home,
        ".local",
        "bin",
        "basaltwater-t3code-pairing-provider",
    )
    drop_in = os.path.join(
        user_home,
        ".config",
        "systemd",
        "user",
        "t3code.service.d",
        "basaltwater.conf",
    )
    pair_wrapper = os.path.join(user_home, ".local", "bin", "t3code-pair")
    environment = _t3_environment(user_home)
    node = _t3_node_binary(drop_in)
    native_runtime = _t3_native_runtime_healthy(node, t3_binary, environment)
    port = _t3_port(drop_in)
    host = _t3_host(drop_in)
    service_environment_ready, service_environment_error = _t3_service_environment_ready(
        user_home, t3_binary, node, host, port,
    )
    service_state_error = ""
    try:
        t3_v2_database(managed_debian_t3_base(Path(user_home)), uid=os.getuid(), allow_symlinks=True)
    except RuntimeError as exc:
        service_state_error = str(exc)
    service_state_ready = not service_state_error
    service_ready_to_start = service_state_ready and service_environment_ready
    gh_path = _tool_path("gh", user_home)
    git_path = _tool_path("git", user_home) or shutil.which("git")
    catalogs = skill_catalogs(
        tool for tool in sorted(SKILL_AGENT_TOOLS) if _tool_path(tool, user_home)
    )
    fixes: list[str] = []

    service = _run_check(
        ["systemctl", "--user", "is-active", "--quiet", _T3_SERVICE_NAME],
        environment=user_bus_environment,
    )
    service_enabled = _t3_service_enabled(user_bus_environment)
    gh_auth = (
        _run_check(
            [gh_path, "auth", "status", "--hostname", "github.com"],
            environment=environment,
        ).returncode
        == 0
        if gh_path
        else False
    )
    git_name = ""
    git_email = ""
    credential_helper = False
    if git_path:
        git_name_result = _run_check(
            [git_path, "config", "--global", "--get", "user.name"],
            environment=environment,
        )
        git_email_result = _run_check(
            [git_path, "config", "--global", "--get", "user.email"],
            environment=environment,
        )
        helper_result = _run_check(
            [
                git_path,
                "config",
                "--global",
                "--get-regexp",
                r"^credential(\..+)?\.helper$",
            ],
            environment=environment,
        )
        git_name = (git_name_result.stdout or "").strip()
        git_email = (git_email_result.stdout or "").strip()
        credential_helper = helper_result.returncode == 0 and bool(
            (helper_result.stdout or "").strip()
        )

    if fix and gh_path and gh_auth:
        setup_git = _run_check(
            [gh_path, "auth", "setup-git", "--hostname", "github.com"],
            environment=environment,
        )
        if setup_git.returncode == 0:
            fixes.append("configured GitHub HTTPS credential helper")
            credential_helper = True
    repair_stop_error = ""
    if (
        fix and service_ready_to_start and t3_binary and node and not native_runtime
        and not is_t3_standalone_binary(t3_binary)
    ):
        # A non-active unit may still be deactivating with a live process.
        # Require a completed stop even when the initial is-active probe failed.
        stop_command = ["systemctl", "--user", "stop", _T3_SERVICE_NAME]
        try:
            stopped = subprocess.run(
                stop_command,
                check=False,
                capture_output=True,
                text=True,
                timeout=30,
                env=user_bus_environment,
            )
        except subprocess.TimeoutExpired as exc:
            detail = " ".join(
                value.decode("utf-8", errors="replace") if isinstance(value, bytes) else value
                for value in (exc.stdout, exc.stderr)
                if value
            )
            repair_stop_error = "systemctl stop timed out" + (f": {detail}" if detail else "")
        except OSError as exc:
            repair_stop_error = f"systemctl stop could not run: {exc}"
        else:
            if stopped.returncode != 0:
                repair_stop_error = (stopped.stderr or stopped.stdout or "").strip()
                if not repair_stop_error:
                    repair_stop_error = f"systemctl stop exited with status {stopped.returncode}"
        if not repair_stop_error:
            native_runtime = _repair_t3_native_runtime(node, t3_binary, environment)
            if native_runtime:
                fixes.append("rebuilt T3 Code native runtime")
            service = subprocess.CompletedProcess([], 1, "", "")
    if fix and service_state_ready and t3_binary and not service_enabled:
        enabled = _run_check(
            ["systemctl", "--user", "enable", _T3_SERVICE_NAME],
            environment=user_bus_environment,
        )
        if enabled.returncode == 0:
            fixes.append("enabled T3 Code service at boot")
    restarted_service = False
    if (
        fix and service_ready_to_start and t3_binary
        and service.returncode != 0 and not repair_stop_error
    ):
        restart_command = ["systemctl", "--user", "restart", _T3_SERVICE_NAME]
        restarted = _run_check(
            restart_command,
            environment=user_bus_environment,
        )
        if restarted.returncode == 0:
            fixes.append("restarted inactive T3 Code service")
            restarted_service = True

    endpoint = False
    startup_error = ""
    if wait_for_startup and not service_state_ready:
        startup_error = "T3 startup wait skipped until the managed database layout is resolved"
    elif wait_for_startup and not service_environment_ready:
        startup_error = "T3 startup wait skipped until service.env is reconciled"
    if wait_for_startup and service_ready_to_start:
        active, endpoint, startup_error = _wait_for_t3_startup(port, user_bus_environment, host=host)
        service = subprocess.CompletedProcess([], 0 if active else 1, "", "")
    else:
        attempts = 10 if restarted_service else 1
        for attempt in range(attempts):
            service = _run_check(
                ["systemctl", "--user", "is-active", "--quiet", _T3_SERVICE_NAME],
                environment=user_bus_environment,
            )
            endpoint = _t3_endpoint_reachable(port, host=host)
            if service.returncode == 0 and endpoint:
                break
            if attempt + 1 < attempts:
                time.sleep(1)
    service_enabled = _t3_service_enabled(user_bus_environment)

    checks = {
        "service_active": service.returncode == 0,
        "service_enabled": service_enabled,
        "runtime": bool(t3_binary),
        "native_runtime": native_runtime,
        "service_environment": service_environment_ready,
        "service_state": service_state_ready,
        "wrapper": os.path.isfile(wrapper) and os.access(wrapper, os.X_OK),
        "pairing_helper": os.path.isfile(pair_wrapper)
        and os.access(pair_wrapper, os.X_OK),
        "endpoint": endpoint,
        "t3_agent_skill": not catalogs or _t3_agent_skills_ready(user_home, catalogs),
    }
    if wait_for_startup:
        checks["startup_ready"] = not startup_error
    required_checks = list(checks)
    healthy = all(checks.values())
    checks["git_identity"] = bool(git_name and git_email)
    warnings: list[str] = []
    running_version = (
        _t3_running_version(host, port)
        if checks["service_active"] and endpoint and port is not None else None
    )
    version_root = t3_version_root(t3_binary) if t3_binary and running_version else None
    selected_version = os.path.basename(version_root) if version_root else None
    if is_t3_service_version(selected_version) and selected_version != running_version:
        warnings.append(f"T3 Code is running {running_version} with {selected_version} selected on disk")
    if running_version and repeated_sleep_denials(user_home):
        warnings.append(
            "T3 repeatedly reported access denied while blocking sleep. "
            "Review Keep awake while agents work in Settings → Maintenance."
        )
    if service_environment_error:
        warnings.append(service_environment_error)
    if service_state_error:
        warnings.append(service_state_error)
    if startup_error:
        warnings.append(startup_error)
    if repair_stop_error:
        warnings.append(f"T3 native runtime repair skipped because the service did not stop: {repair_stop_error}")
    if t3_binary and is_t3_standalone_binary(t3_binary) and not native_runtime:
        warnings.append(
            "T3 standalone native module check failed; restore the matching "
            "upstream release archive and rerun setup. Host npm cannot repair "
            "the embedded Node runtime."
        )
    if not checks["git_identity"]:
        warnings.append("Git author identity is missing; configure user.name and user.email before committing")
    if gh_path:
        checks["gh_authenticated"] = gh_auth
        checks["git_credential_helper"] = credential_helper
        if not gh_auth:
            warnings.append("GitHub CLI is installed but not authenticated; required only for GitHub operations")
        if not credential_helper:
            warnings.append("Git credential helper is missing; authenticated HTTPS Git operations may need configuration")
    report = {
        "capability": "t3code",
        "healthy": healthy,
        "status": "unhealthy" if not healthy else "warning" if warnings else "healthy",
        "checks": checks,
        "required_checks": required_checks,
        "warnings": warnings,
        "runtime": t3_binary,
        "version": _tool_version("t3", t3_binary)
        if checks["runtime"] and t3_binary
        else None,
        "running_version": running_version,
        "git_identity": {
            "name": git_name or None,
            "email": git_email or None,
        },
        "service_log": os.path.join(
            user_home,
            ".t3",
            "userdata",
            "logs",
            "boot-service.log",
        ),
        "fixes": fixes,
    }
    if check_connect:
        # Even "connect status" can migrate an offline database. Never let
        # a staged CLI perform that upgrade as part of a readiness check.
        report["connect"] = (
            inspect_t3_connect(user_home, t3_binary, node, _run_check, environment)
            if service_state_ready and running_version and running_version == selected_version
            else {"status": "unavailable"}
        )
    return report

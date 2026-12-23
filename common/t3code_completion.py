"""Reload Debian T3 only after the successful setup process has exited."""

from __future__ import annotations

import os
from pathlib import Path
import pwd
import select
import subprocess
import sys
import time
import uuid

from lib.atomic_io import read_json_file, write_json_atomic
from lib.config import AGENT_TOOLS, SetupConfig
from lib.machine_state import STATE_DIR, can_manage_system_services
from lib.maintenance_lock import maintenance_lock
from lib.operation_state import OperationStateStore
from lib.refresh import saved_setup_revision
from lib.remote_utils import is_dry_run, run
from lib.setup_rules.web_access import validate_web_interface_settings
from lib.validation import validate_network_port, validate_t3_bind_host
from lib.validators import validate_username


REQUEST_FILE = os.path.join(STATE_DIR, "t3-completion.json")
WORKER = str(Path(__file__).parent / "service_tools" / "t3code_finish.py")

_ISSUES = {
    "setup_running": "Setup has not exited; T3 completion was not applied",
    "setup_unfinished": "Unfinished setup prevents T3 completion",
    "setup_busy": "Setup is still busy; final T3 reload was not applied",
    "service_environment_unready": "T3 reload blocked by the service.env listener check",
    "service_state_unready": "T3 reload blocked by the managed database layout check. "
        "See docs/agents/t3-service.md#runtime-updates-and-recovery",
    "restart_failed": "Final T3 start/reload failed; inspect the user service",
    "restart_not_observed": "Final T3 reload did not produce a new user service invocation",
    "readiness_failed": "Final T3 readiness check failed; inspect the user service",
}


class CompletionError(RuntimeError):
    """A safe diagnostic code without application logs or credential values."""

    def __init__(self, issue: str) -> None:
        super().__init__(_ISSUES[issue])
        self.issue = issue


def _receipt_path(request: str) -> str:
    return str(Path(REQUEST_FILE).with_name(f"t3-completion-{request}.json"))


def _receipt(
    request: str, status: str, issue: str | None = None, *, restart: dict[str, str | float] | None = None,
    agent_readiness: str | None = None,
) -> None:
    write_json_atomic(_receipt_path(request), {
        "schema_version": 1, "id": request, "status": status, "issue": issue,
        "updated_at": time.time(), "provider_turn_verified": False, "restart": restart,
        "agent_readiness": agent_readiness,
    }, mode=0o600)


def _process_start(pid: int) -> str | None:
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19]
    except FileNotFoundError:
        return None


def _wait_for_setup(pid: int, started: str) -> None:
    """Use a process handle and birth identity so PID reuse cannot delay us."""
    if _process_start(pid) != started:
        return
    try:
        descriptor = os.pidfd_open(pid)
    except ProcessLookupError:
        return
    try:
        if _process_start(pid) != started:
            return
        if not select.select([descriptor], [], [], 600)[0]:
            raise CompletionError("setup_running")
    finally:
        os.close(descriptor)


def queue_completion(config: SetupConfig) -> None:
    """Queue a final reload after provider, skill and state work."""
    if (is_dry_run() or "t3code" not in (config.web_interfaces or [])
            or not can_manage_system_services(config.machine_type)):
        return
    if not validate_username(config.username):
        raise ValueError("Invalid T3 completion user")
    validate_web_interface_settings(config)
    setup_revision = saved_setup_revision()
    started = _process_start(os.getpid())
    if started is None:
        raise RuntimeError("Cannot identify the setup process for safe T3 completion")
    request = uuid.uuid4().hex
    host = config.web_interface_host or "127.0.0.1"
    write_json_atomic(REQUEST_FILE, {
        "id": request, "username": config.username, "host": host,
        "port": config.web_interface_port, "setup_revision": setup_revision,
        "agent_tools": config.selected_agent_tools(),
    }, mode=0o600)
    _receipt(request, "dispatching")
    unit = "basaltwater-t3-finish-" + request
    print(f"Completion journal: sudo journalctl -u {unit}.service -n 30 --no-pager", flush=True)
    print(f"Private completion receipt: {_receipt_path(request)}", flush=True)
    try:
        # Type=exec confirms dispatch. The detached worker waits for the
        # setup process to exit before trying to acquire maintenance ownership.
        result = run([
            "/usr/bin/systemd-run", "--quiet", "--unit=" + unit,
            "--property=Type=exec", "--property=UMask=0077", "--property=StandardInput=null",
            "--property=StandardOutput=null", "--property=StandardError=journal",
            "--working-directory=/", "--", sys.executable, "-I", "-B", WORKER,
            request, str(os.getpid()), started,
        ], check=False, capture_output=True, timeout=30)
    except Exception:
        # A timeout can lose the dispatch reply after systemd accepted the unit.
        _receipt(request, "dispatch_uncertain", "dispatch_uncertain")
        raise
    if result.returncode:
        _receipt(request, "failed", "dispatch_failed")
        raise RuntimeError("Could not queue the final T3 reload. Inspect the service before retrying.")
    _receipt(request, "queued")
    print("T3 Code will start/reload after setup exits; active T3 terminals may disconnect.")


def complete(request: str, pid: int, started: str) -> str:
    """Finish outside the T3 cgroup, excluding setup and source replacement."""
    if (len(request) != 32 or any(c not in "0123456789abcdef" for c in request)
            or pid <= 0 or not started.isdecimal()):
        raise ValueError("Invalid T3 completion identity")
    restart: dict[str, str | float] = {}
    try:
        outcome, readiness = _complete(request, pid, started, restart)
        _receipt(request, outcome, restart=restart or None, agent_readiness=readiness)
        return outcome
    except Exception as exc:
        issue = exc.issue if isinstance(exc, CompletionError) else "completion_failed"
        _receipt(request, "failed", issue, restart=restart or None)
        raise


def _refresh_readiness(username: str, account: pwd.struct_passwd, tools: object) -> str:
    """Record final evidence as the service user without gating a successful restart."""
    if (not account.pw_uid or not isinstance(tools, list) or not tools
            or any(tool not in AGENT_TOOLS for tool in tools)):
        return "unavailable"
    runtime = f"/run/user/{account.pw_uid}"
    try:
        result = run([
            "/usr/sbin/runuser", "-u", username, "--", "/usr/bin/env", "-i",
            f"HOME={account.pw_dir}", f"USER={username}", f"LOGNAME={username}",
            "PATH=/usr/local/bin:/usr/bin:/bin", f"XDG_RUNTIME_DIR={runtime}",
            f"DBUS_SESSION_BUS_ADDRESS=unix:path={runtime}/bus",
            sys.executable, "-I", "-B", WORKER, "--record-readiness", *tools,
        ], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=90)
    except OSError:
        return "unavailable"
    return {0: "healthy", 3: "unhealthy"}.get(result.returncode, "unavailable")


def _complete(
    request: str, pid: int, started: str, restart: dict[str, str | float],
) -> tuple[str, str | None]:
    from common.t3code_steps import (
        T3ServiceRestartError,
        _active_t3_binary,
        _require_t3_service_environment,
        _restart_t3_service,
        _wait_for_t3_service,
    )

    _wait_for_setup(pid, started)
    # A refresh worker may still be closing its private argument file after
    # the target runner exits. Never restart across another setup/refresh.
    for attempt in range(60):
        with maintenance_lock() as acquired:
            if acquired:
                with OperationStateStore(os.path.join(STATE_DIR, "setup-operation.json")).ownership() as store:
                    if store.load() is not None:
                        raise CompletionError("setup_unfinished")
                    data = read_json_file(REQUEST_FILE)
                    if data.get("id") != request or data.get("setup_revision") != saved_setup_revision():
                        return "superseded", None  # A newer setup can also opt out of T3.
                    username = data.get("username")
                    if not validate_username(username):
                        raise ValueError("Invalid T3 completion user")
                    # Exposure policy was validated before installation and
                    # queueing. This worker only validates its readiness target;
                    # it does not change the listener or its firewall rules.
                    host = validate_t3_bind_host(data.get("host"))
                    port = validate_network_port(data.get("port"), "T3 Code port")
                    account = pwd.getpwnam(username)
                    try:
                        _require_t3_service_environment(username, account.pw_dir, host, port)
                    except RuntimeError as exc:
                        raise CompletionError("service_environment_unready") from exc
                    _receipt(request, "restarting")
                    binary = _active_t3_binary(account.pw_dir)
                    restart_started = time.monotonic()
                    try:
                        method = _restart_t3_service(username, account.pw_uid, account.pw_dir, binary)
                    except T3ServiceRestartError as exc:
                        raise CompletionError(exc.issue) from exc
                    readiness_started = time.monotonic()
                    restart.update(method=method, elapsed_seconds=round(readiness_started - restart_started, 3))
                    _receipt(request, "checking_readiness", restart=restart)
                    try:
                        _wait_for_t3_service(username, account.pw_uid, host, port, account.pw_dir)
                    except (RuntimeError, OSError) as exc:
                        raise CompletionError("readiness_failed") from exc
                    restart["local_readiness_seconds"] = round(time.monotonic() - readiness_started, 3)
                    return "ready", _refresh_readiness(username, account, data.get("agent_tools"))
        if attempt < 59:
            time.sleep(1)
    raise CompletionError("setup_busy")

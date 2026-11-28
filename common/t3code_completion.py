"""Reload Debian T3 only after the successful setup process has exited."""

from __future__ import annotations

import os
from pathlib import Path
import pwd
import select
import sys
import time
import uuid

from lib.atomic_io import read_json_file, write_json_atomic
from lib.config import SetupConfig
from lib.machine_state import STATE_DIR, can_manage_system_services
from lib.maintenance_lock import maintenance_lock
from lib.operation_state import OperationStateStore
from lib.remote_utils import is_dry_run, run
from lib.t3code_runtime import is_t3_stable_service_version, is_t3_standalone_binary
from lib.validation import (
    validate_filesystem_path,
    validate_network_port,
    validate_t3_bind_host,
    validate_web_interface_settings,
)
from lib.validators import validate_username


REQUEST_FILE = os.path.join(STATE_DIR, "t3-completion.json")
WORKER = str(Path(__file__).parent / "service_tools" / "t3code_finish.py")
_T3_TUNNEL_HANDOFF_MIN_VERSION = (0, 1, 12)

_ISSUES = {
    "setup_running": "Setup has not exited; T3 completion was not applied",
    "setup_unfinished": "Unfinished setup prevents T3 completion",
    "setup_busy": "Setup is still busy; final T3 reload was not applied",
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


def _receipt(request: str, status: str, issue: str | None = None) -> None:
    write_json_atomic(_receipt_path(request), {
        "schema_version": 1, "id": request, "status": status, "issue": issue,
        "updated_at": time.time(), "provider_turn_verified": False,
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
    """Queue a final reload after provider, skill, state and notification work."""
    if (is_dry_run() or "t3code" not in (config.web_interfaces or [])
            or not can_manage_system_services(config.machine_type)):
        return
    if not validate_username(config.username):
        raise ValueError("Invalid T3 completion user")
    validate_web_interface_settings(config)
    request = uuid.uuid4().hex
    host = config.web_interface_host or "127.0.0.1"
    write_json_atomic(REQUEST_FILE, {
        "id": request, "username": config.username, "host": host,
        "port": config.web_interface_port,
    }, mode=0o600)
    started = _process_start(os.getpid())
    if started is None:
        raise RuntimeError("Cannot identify the setup process for safe T3 completion")
    _receipt(request, "queued")
    unit = "basaltwater-t3-finish-" + request
    try:
        # Type=exec confirms dispatch. The detached worker waits for the
        # setup process to exit before trying to acquire maintenance ownership.
        result = run([
            "/usr/bin/systemd-run", "--quiet", "--unit=" + unit,
            "--property=Type=exec", "--property=UMask=0077", "--property=StandardInput=null",
            "--property=StandardOutput=null", "--property=StandardError=journal",
            "--working-directory=/", "--", sys.executable, "-I", WORKER,
            request, str(os.getpid()), started,
        ], check=False, capture_output=True, timeout=30)
    except Exception:
        # A timeout can lose the dispatch reply after systemd accepted the unit.
        _receipt(request, "dispatch_uncertain", "dispatch_uncertain")
        raise
    if result.returncode:
        _receipt(request, "failed", "dispatch_failed")
        raise RuntimeError("Could not queue the final T3 reload; inspect the service before retrying")
    print("T3 Code will start/reload after setup exits; active T3 terminals may disconnect.")
    print(f"Completion journal: sudo journalctl -u {unit}.service -n 30 --no-pager")
    print(f"Private completion receipt: {_receipt_path(request)}")


def complete(request: str, pid: int, started: str) -> str:
    """Finish outside the T3 cgroup, excluding setup and source replacement."""
    if (len(request) != 32 or any(c not in "0123456789abcdef" for c in request)
            or pid <= 0 or not started.isdecimal()):
        raise ValueError("Invalid T3 completion identity")
    try:
        _receipt(request, "waiting_for_setup")
        outcome = _complete(request, pid, started)
        _receipt(request, outcome)
        return outcome
    except Exception as exc:
        _receipt(request, "failed", exc.issue if isinstance(exc, CompletionError) else "completion_failed")
        raise


def _restart_t3_service(username: str, uid: int, home: str) -> None:
    """Use T3's tunnel-preserving restart when supported by the active runtime."""
    from common.t3code_steps import (
        T3_SERVICE_NAME,
        _active_t3_binary,
        _t3_service_invocation,
        _user_systemctl,
    )

    validate_filesystem_path(home)
    if not os.path.isabs(home):
        raise CompletionError("restart_failed")
    binary = _active_t3_binary(home)
    version = Path(binary).parent.name if binary else ""
    try:
        if binary is None or not (
            is_t3_standalone_binary(binary)
            and is_t3_stable_service_version(version)
            and tuple(map(int, version.split("."))) >= _T3_TUNNEL_HANDOFF_MIN_VERSION
        ):
            if _user_systemctl(username, uid, "restart", T3_SERVICE_NAME).returncode:
                raise CompletionError("restart_failed")
            return

        previous_invocation = _t3_service_invocation(username, uid)
        # T3 tells the outgoing server to retain its Connect tunnel allocation.
        # Run as the target account with its user manager and a clean environment.
        result = run([
            "/usr/sbin/runuser", "-u", username, "--", "/usr/bin/env", "-i",
            f"HOME={home}", f"USER={username}", f"LOGNAME={username}",
            "PATH=/usr/sbin:/usr/bin:/sbin:/bin", f"XDG_RUNTIME_DIR=/run/user/{uid}",
            f"DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/{uid}/bus",
            binary, "service", "restart", "--base-dir", os.path.join(home, ".t3"),
        ], check=False, capture_output=True, timeout=180)
        if result.returncode:
            raise CompletionError("restart_failed")
        # The native CLI can exit successfully after skipping a mismatched unit.
        invocation = _t3_service_invocation(username, uid)
        if invocation is None or invocation == previous_invocation:
            raise CompletionError("restart_not_observed")
    except CompletionError:
        raise
    except (OSError, RuntimeError) as exc:
        raise CompletionError("restart_failed") from exc


def _complete(request: str, pid: int, started: str) -> str:
    from common.t3code_steps import _wait_for_t3_service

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
                    if data.get("id") != request:
                        return "superseded"  # A newer successful setup owns completion.
                    username = data.get("username")
                    if not validate_username(username):
                        raise ValueError("Invalid T3 completion user")
                    # Exposure policy was validated before installation and
                    # queueing. This worker only validates its readiness target;
                    # it does not change the listener or its firewall rules.
                    host = validate_t3_bind_host(data.get("host"))
                    port = validate_network_port(data.get("port"), "T3 Code port")
                    account = pwd.getpwnam(username)
                    _receipt(request, "restarting")
                    _restart_t3_service(username, account.pw_uid, account.pw_dir)
                    _receipt(request, "checking_readiness")
                    try:
                        _wait_for_t3_service(username, account.pw_uid, host, port, account.pw_dir)
                    except (RuntimeError, OSError) as exc:
                        raise CompletionError("readiness_failed") from exc
                    return "ready"
        if attempt < 59:
            time.sleep(1)
    raise CompletionError("setup_busy")

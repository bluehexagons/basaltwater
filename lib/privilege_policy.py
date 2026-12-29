"""Strict, administrator-owned policy for the agent privilege broker."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import stat
from urllib.parse import urlsplit

from lib.process_holder import valid_thread_id
from lib.validation import validate_filesystem_path, validate_network_ip, validate_no_control_characters
from lib.validators import validate_host
from lib.admin_actions import action_spec, dispatch_argv
from lib.data_actions import DATA_ACTIONS, data_dispatch_argv, validate_data_action
from lib.samba_accounts import ACCOUNT_ACTIONS, PASSWORD_ACTIONS, account_dispatch_argv, account_effect, validate_account_action
from lib.samba_shares import share_dispatch_argv, share_label, share_name, validate_share_action
from lib.storage_routines import routine_dispatch_argv, routine_effect, routine_label, validate_routine_action
from lib.privilege_execution import (
    COMMAND_TIMEOUT_SECONDS, SCRIPT_INTERPRETERS, validate_output_mode, validate_runtime, validate_script,
)

CONFIG_DIR = "/etc/basaltwater/privilege-broker"
POLICY_PATH = CONFIG_DIR + "/policy.json"
REQUEST_SOCKET = "/run/basaltwater-privilege-broker/request.sock"
APPROVAL_SOCKET = "/run/basaltwater-privilege-broker/approval.sock"
PANEL_APPROVAL_SOCKET = "/run/basaltwater-privilege-approval/http.sock"
DATABASE_PATH = "/var/lib/basaltwater-privilege-broker/requests.sqlite3"
WEB_USER = "basaltwater-approval"
MAX_MESSAGE = 16384
DEFAULT_REQUEST_TTL_SECONDS = 24 * 60 * 60
MAX_REQUEST_TTL_SECONDS = 7 * DEFAULT_REQUEST_TTL_SECONDS
UNIT_PATTERN = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,180}\.service\Z")
COMMAND_NAME_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.+-]{0,127}\Z")
ID_PATTERN = re.compile(r"[a-f0-9]{32}\Z")


def canonical(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def digest(value: object) -> str:
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def protected_path(path: str, *, directory: bool = False, check_ancestors: bool = True) -> None:
    """Reject symlinks and non-root-writable-only paths, including ancestors."""
    validate_filesystem_path(path)
    if not os.path.isabs(path) or os.path.normpath(path) != path:
        raise ValueError("Protected paths must be absolute and normalized")
    target = Path(path)
    try:
        info = target.lstat()
    except FileNotFoundError:
        raise ValueError(f"Path does not exist: {path}") from None
    if (
        info.st_uid != 0 or info.st_mode & 0o022
        or (directory and not stat.S_ISDIR(info.st_mode))
        or (not directory and not stat.S_ISREG(info.st_mode))
    ):
        raise ValueError(f"Unsafe privileged path: {target}")
    if not check_ancestors:
        return
    for candidate in target.parents:
        info = candidate.lstat()
        if info.st_uid != 0 or info.st_mode & 0o022 or not stat.S_ISDIR(info.st_mode):
            raise ValueError(f"Unsafe privileged path: {candidate}")


def protected_file_stamp(path: str) -> tuple[int, ...]:
    """Return what changes when a protected file is edited or replaced."""
    protected_path(path)
    info = os.stat(path, follow_symlinks=False)
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def validate_policy(value: object) -> dict:
    required = {"version", "machine", "origin", "requester_uid", "ttl_seconds", "services", "reboot"}
    optional = {"commands", "max_review_seconds", "max_runtime_seconds", "scripts", "secrets", "secret_threads", "software"}
    if not isinstance(value, dict) or not required <= value.keys() <= required | optional:
        raise ValueError("Invalid broker policy fields")
    if type(value["version"]) is not int or value["version"] != 1:
        raise ValueError("Unsupported broker policy version")
    if not isinstance(value["machine"], str) or not ID_PATTERN.fullmatch(value["machine"]):
        raise ValueError("machine must be a unique 32-character hexadecimal installation ID")
    if type(value["requester_uid"]) is not int or value["requester_uid"] <= 0:
        raise ValueError("requester_uid must identify a non-root account")
    if type(value["ttl_seconds"]) is not int or not 30 <= value["ttl_seconds"] <= MAX_REQUEST_TTL_SECONDS:
        raise ValueError(f"ttl_seconds must be between 30 and {MAX_REQUEST_TTL_SECONDS}")
    maximum = value.get("max_review_seconds", value["ttl_seconds"])
    if type(maximum) is not int or not value["ttl_seconds"] <= maximum <= MAX_REQUEST_TTL_SECONDS:
        raise ValueError("max_review_seconds must cover the default window and be at most seven days")
    if "max_runtime_seconds" in value:
        validate_runtime(value["max_runtime_seconds"])
    origin = value["origin"]
    if not isinstance(origin, str):
        raise ValueError("origin must be an HTTP or HTTPS origin")
    validate_no_control_characters(origin, "origin")
    parsed = urlsplit(origin)
    if parsed.hostname and ":" in parsed.hostname:
        validate_network_ip(parsed.hostname, "approval origin address")
        valid_host = True
    else:
        valid_host = bool(parsed.hostname and validate_host(parsed.hostname))
    if (parsed.scheme not in {"http", "https"} or not valid_host
        or parsed.username or parsed.password or parsed.path or parsed.query or parsed.fragment
        or parsed.port is None or not 1 <= parsed.port <= 65535
        or not re.fullmatch(r"https?://[A-Za-z0-9.\[\]:-]+", origin)):
        raise ValueError("origin must be an HTTP or HTTPS origin with an explicit port")
    hostname = f"[{parsed.hostname}]" if ":" in parsed.hostname else parsed.hostname
    if origin != f"{parsed.scheme}://{hostname}:{parsed.port}":
        raise ValueError("origin must use a lowercase hostname and canonical port")
    services = value["services"]
    if not isinstance(services, dict) or len(services) > 32:
        raise ValueError("services must be a mapping of up to 32 exact unit names")
    for unit, decision in services.items():
        if not UNIT_PATTERN.fullmatch(unit) or decision not in ("approve", "allow"):
            raise ValueError("Service rules require exact .service names and approve/allow decisions")
    if value["reboot"] not in ("deny", "approve"):
        raise ValueError("Reboot may only be denied or individually approved")
    # Version-one policy files predate general command approvals. Normalize them
    # in memory and let the next setup run persist the explicit setting.
    if "commands" not in value:
        value["commands"] = "approve"
    if value["commands"] != "approve":
        raise ValueError("Commands must require individual approval")
    if value.get("software", "approve") not in ("approve", "deny"):
        raise ValueError("Software installations may only be denied or individually approved")
    if value.get("scripts", "approve") not in ("approve", "deny"):
        raise ValueError("Scripts may only be denied or individually approved")
    if value.get("secrets", "approve") not in ("approve", "deny"):
        raise ValueError("Secrets may only be denied or individually approved")
    if "secret_threads" in value:
        threads = value["secret_threads"]
        if (not isinstance(threads, list) or len(threads) > 64
                or not all(valid_thread_id(thread) for thread in threads)
                or len(set(threads)) != len(threads)):
            raise ValueError("secret_threads must list up to 64 distinct T3 thread IDs")
    return value


def load_policy(path: str = POLICY_PATH) -> dict:
    protected_path(path)
    with open(path, "rb") as source:
        data = source.read(MAX_MESSAGE + 1)
    if len(data) > MAX_MESSAGE:
        raise ValueError("Broker policy exceeds size limit")
    return validate_policy(json.loads(data))


def validate_command_argv(argv: object) -> list[str]:
    """Validate the same exact argument vector at review and execution boundaries."""
    if (not isinstance(argv, list) or not 1 <= len(argv) <= 64
        or any(not isinstance(argument, str) or not argument or len(argument) > 512
               or any(ord(character) < 32 or ord(character) == 127 for character in argument)
               for argument in argv)):
        raise ValueError("Command must be a bounded argument vector without control characters")
    executable = argv[0]
    if (executable == "sudo" or (not executable.startswith("/")
        and not COMMAND_NAME_PATTERN.fullmatch(executable))):
        raise ValueError("Command executable must be a path or simple program name, without sudo")
    return argv


def _job_runtime(policy: dict, parameters: dict) -> int:
    maximum = policy.get("max_runtime_seconds")
    default_runtime = min(COMMAND_TIMEOUT_SECONDS, maximum) if maximum is not None else COMMAND_TIMEOUT_SECONDS
    runtime = validate_runtime(parameters.get("runtime_seconds", default_runtime))
    if maximum is not None and runtime > maximum:
        raise ValueError("Requested runtime exceeds administrator policy")
    return runtime


def _job_effect(subject: str, runtime: int, parameters: dict) -> str:
    shared = validate_output_mode(parameters.get("output", "private")) == "requester"
    return (f"Run {subject} once as root with host filesystem, device and network access for up to {runtime} seconds, "
            "supervised independently of the panel. Combined output is logged and "
            + ("shared with the requesting account." if shared else "visible only on approval pages."))


def operation_plan(policy: dict, uid: int, operation: str, parameters: object) -> dict:
    if uid != policy["requester_uid"]:
        raise PermissionError("Account is not authorized to request privileges")
    if not isinstance(parameters, dict):
        raise ValueError("parameters must be an object")
    if operation == "service.restart" and set(parameters) == {"unit"}:
        unit = parameters["unit"]
        if not isinstance(unit, str) or not UNIT_PATTERN.fullmatch(unit):
            raise ValueError("Invalid service name")
        mode = policy["services"].get(unit, "deny")
        argv = ["/usr/bin/systemctl", "--no-ask-password", "restart", "--", unit]
        effect = f"Restart {unit}; active work and dependent services may be interrupted."
    elif operation == "system.reboot" and not parameters:
        mode = policy["reboot"]
        argv = ["/usr/bin/systemctl", "--no-ask-password", "reboot"]
        effect = "Reboot this VM; all sessions and running work will be interrupted."
    elif operation == "admin.run" and set(parameters) == {"action"}:
        action = parameters["action"]
        spec = action_spec(action)
        mode = policy["reboot"] if action in {"reboot", "reboot-warning", "shutdown"} else "approve"
        argv = dispatch_argv(action)
        effect = spec["effect"]
        if action != "cancel-shutdown":
            effect += " Run independently of the panel with a six-hour limit; dispatch does not prove completion."
    elif operation == "data.run":
        parameters = validate_data_action(parameters)
        # Only verification may update a finding without a decision-side review.
        mode = "allow" if parameters["action"] == "verify" else "approve"
        argv = data_dispatch_argv(parameters)
        effect = DATA_ACTIONS[parameters["action"]][1] + " Run once independently of the panel with a six-hour limit. A changed finding or file is rejected; dispatch does not prove recovery."
        if "items" in parameters:
            effect += f" Exact reviewed batch: {len(parameters['items'])} files. Interrupted items require a fresh individual review; no automatic replay."
    elif operation == "data.routine":
        parameters = validate_routine_action(parameters)
        mode = "approve"
        argv = routine_dispatch_argv(parameters)
        effect = routine_label(parameters) + ". " + routine_effect(parameters)
        effect += " Reject changed configuration or pause state. Use the shared setup and storage locks. Run independently of the panel with a six-hour limit; dispatch does not prove completion."
    elif operation == "samba.shares":
        parameters = validate_share_action(parameters)
        mode = "approve"
        argv = share_dispatch_argv(parameters)
        effect = (share_label(parameters) + " " + share_name(parameters)
                  + ". Reconcile all saved managed shares and recursively apply their group permissions; "
                  "preserve account credentials and login flags. Removal retains files and accounts. "
                  "Validate and reload Samba, then save only the share declarations. Reject a changed review; "
                  "an interrupted change can leave partial permissions and a setup recovery guard. "
                  "Run independently of the panel with a one-hour limit; dispatch does not prove completion.")
    elif operation == "samba.account":
        parameters = validate_account_action(parameters)
        mode = "approve"
        argv = account_dispatch_argv(parameters)
        effect = (ACCOUNT_ACTIONS[parameters["action"]] + " for " + parameters["username"]
                  + ". " + account_effect(parameters["action"])
                  + ("The staged password expires after one hour or broker restart. "
                     if parameters["action"] in PASSWORD_ACTIONS else "")
                  + "Existing SMB sessions may continue. Reject changed account/configuration metadata; "
                  "run once in a supervised root service with a 45-second limit and wait for its result.")
    elif operation == "headscale.admin":
        from lib.headscale.portal import require_installed, review, validate_action

        require_installed()
        parameters = validate_action(parameters)
        endpoint, effect = review(parameters)
        mode = "approve"
        argv = []  # In-process fixed native adapter, never a shell command.
    elif operation == "software.install":
        from lib.software_requests import reviewed_install
        if policy.get("software") == "deny":
            raise PermissionError("Software installation is disabled by administrator policy")
        ceiling = policy.get("max_runtime_seconds")
        runtime = validate_runtime(parameters.get("runtime_seconds", min(3600, ceiling) if ceiling else 3600))
        if ceiling is not None and runtime > ceiling:
            raise ValueError("Requested runtime exceeds administrator policy")
        software, argv, effect = reviewed_install(parameters)
        mode = "approve"
    elif operation == "command.run" and {"argv"} <= set(parameters) <= {"argv", "runtime_seconds", "output"}:
        argv = validate_command_argv(parameters["argv"])
        mode = policy.get("commands", "approve")
        runtime = _job_runtime(policy, parameters)
        effect = _job_effect("this exact command", runtime, parameters)
    elif operation == "script.run" and {"script", "interpreter"} <= set(parameters) <= {
            "script", "interpreter", "runtime_seconds", "output"}:
        if policy.get("scripts", "approve") == "deny":
            raise PermissionError("Scripts are disabled by administrator policy")
        validate_script(parameters["script"])
        if parameters["interpreter"] not in SCRIPT_INTERPRETERS:
            raise ValueError("Script interpreter must be one of: " + ", ".join(SCRIPT_INTERPRETERS))
        argv = [parameters["interpreter"]]
        mode = "approve"
        runtime = _job_runtime(policy, parameters)
        effect = _job_effect(f"this exact {parameters['interpreter']} script", runtime, parameters)
    else:
        raise ValueError("Unknown operation or parameters")
    if mode == "deny":
        raise PermissionError("Operation is not registered in administrator policy")
    plan = {"machine": policy["machine"], "uid": uid, "operation": operation,
            "parameters": parameters, "argv": argv, "effect": effect,
            "policy_digest": digest(policy), "mode": mode}
    if operation == "headscale.admin":
        plan["headscale_endpoint"] = endpoint
    if operation in {"command.run", "script.run"}:
        plan["runtime_seconds"] = runtime
    if operation == "software.install":
        plan["software"] = software
        plan["runtime_seconds"] = runtime
        plan["effect"] += f" Execution limit: {runtime} seconds."
    return plan

"""Unprivileged client for requesting and observing broker operations."""

from __future__ import annotations

import argparse
import json
import re
import socket
import sys
import time

from lib.privilege_policy import (
    DEFAULT_REQUEST_TTL_SECONDS, ID_PATTERN, MAX_MESSAGE, MAX_REQUEST_TTL_SECONDS,
    REQUEST_SOCKET, canonical,
)
from lib.admin_status import FAILURE_LABELS, STAGE_LABELS, sanitize_admin_status
from lib.atomic_io import read_regular_file
from lib.privilege_execution import (
    JOB_FAILURES, MAX_REQUEST_PAGE, MAX_RUNTIME_SECONDS, MAX_SCRIPT_BYTES, REQUESTS_PER_PAGE, SCRIPT_INTERPRETERS,
    validate_runtime, validate_script,
)
from lib.tool_results import exception_issue, exit_status, failure, from_report, success, write_result

# Requests in these states may still change without another decision.
IN_PROGRESS_STATES = frozenset({"approved", "awaiting_controller", "saving", "ready", "executing", "running", "stopping"})
FOLLOW_INTERVAL_SECONDS = 2


class PrivilegeRequestRejected(ValueError):
    """The broker definitively rejected a request before accepting work."""


class PrivilegeRequestUnconfirmed(ValueError):
    """The broker response did not establish whether a request was accepted."""


class PrivilegeBrokerUnavailable(ConnectionError):
    """The request socket could not be connected to before sending a request."""


def exchange(message: dict, path: str = REQUEST_SOCKET, *, timeout: float | None = None) -> dict:
    data = (canonical(message) + "\n").encode()
    if len(data) > MAX_MESSAGE:
        raise ValueError("Request exceeds size limit")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        # Planning an installation or starting a key agent takes longer than reading state.
        slow = message.get("operation") == "software.install" or message.get("action") in {"software-claim", "secrets"}
        connection.settimeout(timeout if timeout is not None else 55 if slow else 5)
        try:
            connection.connect(path)
        except (FileNotFoundError, ConnectionRefusedError) as exc:
            raise PrivilegeBrokerUnavailable(str(exc)) from exc
        connection.sendall(data)
        with connection.makefile("rb") as stream:
            raw = stream.readline(MAX_MESSAGE + 1)
    if len(raw) <= MAX_MESSAGE and not raw.endswith(b"\n") and message.get("action") in {"status", "log"}:
        raise ConnectionResetError("The broker closed the connection before the reply was complete")
    if len(raw) > MAX_MESSAGE or not raw.endswith(b"\n"):
        raise PrivilegeRequestUnconfirmed("Invalid broker response framing; request acceptance is unknown")
    try:
        response = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise PrivilegeRequestUnconfirmed("Malformed broker response; request acceptance is unknown") from exc
    if not isinstance(response, dict):
        raise PrivilegeRequestUnconfirmed("Invalid broker response; request acceptance is unknown")
    if response.get("ok") is False:
        error = response.get("error")
        detail = error if isinstance(error, str) and error else "Broker returned an invalid error response"
        if (message.get("action") in {"request", "stop", "log", "cancel", "secrets", "headscale-register"} and response.get("code") == "request_rejected"
                and set(response) == {"ok", "code", "error"} and isinstance(error, str) and error):
            raise PrivilegeRequestRejected(error)
        if message.get("action") == "secrets":
            raise PrivilegeRequestUnconfirmed("The broker did not complete this call. If this machine was set up before Basaltwater "
                                              "had a secret store, its owner needs to rerun setup")
        raise PrivilegeRequestUnconfirmed("Broker did not confirm request acceptance: " + detail)
    if response.get("ok") is not True or not isinstance(response.get("result"), dict):
        raise PrivilegeRequestUnconfirmed("Invalid broker result; request acceptance is unknown")
    result = response["result"]
    action = message.get("action")
    if action in {"request", "headscale-register"}:
        request_id = result.get("id")
        if not isinstance(request_id, str) or not ID_PATTERN.fullmatch(request_id):
            raise PrivilegeRequestUnconfirmed(
                "Broker response did not confirm a valid request ID; request acceptance is unknown"
            )
    elif action in {"status", "cancel", "decide", "software-claim", "software-saved", "stop", "log"}:
        request_id = result.get("id")
        if (not isinstance(request_id, str) or not ID_PATTERN.fullmatch(request_id)
                or request_id != message.get("id")):
            raise PrivilegeRequestUnconfirmed(
                "Broker response did not confirm the requested ID; outcome is unknown"
            )
    return result


def _wait_for_request(request_id: str, until: str, timeout: int) -> dict:
    if not ID_PATTERN.fullmatch(request_id):
        raise ValueError("Invalid request ID")
    if not 0 <= timeout <= MAX_REQUEST_TTL_SECONDS + MAX_RUNTIME_SECONDS:
        raise ValueError("Wait timeout must be between zero and seven days plus six hours")
    message = {"action": "status", "id": request_id}
    waiting = {"pending"} if until == "decision" else {"pending", *IN_PROGRESS_STATES}
    if timeout == 0:
        result = exchange(message)
        if result["state"] not in waiting:
            return result
    else:
        deadline = time.monotonic() + timeout
        delay = 1
        result = {"id": request_id, "state": "unknown"}
        while (remaining := deadline - time.monotonic()) > 0:
            try:
                result = exchange(message, timeout=min(5, remaining))
            except (ConnectionError, TimeoutError):
                # A service restart or slow broker must not discard the receipt.
                pass
            else:
                if result["state"] not in waiting:
                    return result
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(delay, remaining))
            delay = min(delay * 2, 15)
    return {**result, "ok": False, "issue": "wait_timeout",
            "error": "No further outcome was observed within the local wait budget"}


def read_script(path: str) -> str:
    """Read a script file, or standard input for "-", as validated UTF-8 text."""
    if path == "-":
        data = sys.stdin.buffer.read(MAX_SCRIPT_BYTES + 1)
    else:
        data = read_regular_file(path, max_bytes=MAX_SCRIPT_BYTES, label="Script")
    if len(data) > MAX_SCRIPT_BYTES:
        raise ValueError(f"Script exceeds {MAX_SCRIPT_BYTES} bytes")
    try:
        script = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("Script must be UTF-8 text") from exc
    return validate_script(script)


def _job_lines(result: dict) -> list[str]:
    """Describe a job's outcome and latest status for terminal output."""
    execution = result.get("execution")
    job = execution.get("job") if isinstance(execution, dict) else None
    if not isinstance(job, dict):
        return []
    lines = []
    if execution.get("exit_code") is not None:
        lines.append(f"Exit code: {execution['exit_code']}")
    if execution.get("failure"):
        lines.append("Result: " + JOB_FAILURES.get(execution["failure"], str(execution["failure"])))
    if type(job.get("started")) in {int, float} and type(job.get("finished")) in {int, float}:
        lines.append(f"Duration: {round(job['finished'] - job['started'])} seconds")
    if job.get("result_overdue"):
        lines.append("The broker is still waiting for a result past the expected finish time.")
    if job.get("output_private"):
        lines.append("Output: visible only on approval pages")
    elif job.get("summary"):
        lines.append("Status: " + job["summary"].replace("\n", "\n        "))
    return lines


def _read_log(request_id: str, offset: int | None, *, follow: bool, timeout: int, json_output: bool) -> dict:
    """Read job output to its current end; when following, keep reading until the job settles."""
    deadline = time.monotonic() + timeout
    chunk = {"id": request_id, "state": "unknown", "size": 0, "next_offset": offset,
             "truncated": False, "incomplete": False, "summary": None, "complete": False, "available": False}
    position, start, parts = offset, None, []
    idle = 0
    timed_out = False
    while not follow or (remaining := deadline - time.monotonic()) > 0:
        message = {"action": "log", "id": request_id, "offset": position}
        try:
            chunk = exchange(message, timeout=min(5, remaining)) if follow else exchange(message)
        except (ConnectionError, TimeoutError):
            if not follow:
                raise
            time.sleep(min(FOLLOW_INTERVAL_SECONDS, max(0.0, deadline - time.monotonic())))
            continue
        if start is None:
            start = chunk["offset"]
        if json_output:
            parts.append(chunk["data"])
        else:
            sys.stdout.write(chunk["data"])
            sys.stdout.flush()
        position = chunk["next_offset"]
        caught_up = position >= chunk["size"] or position <= chunk["offset"]
        settled = chunk["state"] not in {"pending", *IN_PROGRESS_STATES}
        if caught_up and (not follow or settled and chunk["complete"]):
            break
        if caught_up:
            # Poll quickly while output may arrive; back off while waiting for a decision.
            idle = idle + 1 if chunk["state"] == "pending" else 0
            time.sleep(min(FOLLOW_INTERVAL_SECONDS * 2 ** min(idle, 3), max(0.0, deadline - time.monotonic())))
    else:
        timed_out = True
    result = {key: chunk[key] for key in ("id", "state", "size", "next_offset", "truncated", "incomplete",
                                          "summary", "complete", "available")}
    result["offset"] = start if start is not None else offset
    if timed_out:
        result.update(issue="wait_timeout", error="Log follow reached its local wait limit.")
    if chunk.get("result_overdue"):
        result["result_overdue"] = True
    if json_output:
        result["data"] = "".join(parts)
    return result


def duration(value: str) -> int:
    match = re.fullmatch(r"([0-9]{1,8})([smhd]?)", value)
    if not match:
        raise argparse.ArgumentTypeError("Use seconds or a duration such as 15m, 4h, or 2d")
    return int(match[1]) * {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}[match[2]]


def add_privilege_parser(commands: argparse._SubParsersAction) -> None:
    parser = commands.add_parser("privilege", help="Request a privileged operation for browser approval")
    actions = parser.add_subparsers(dest="privilege_command", required=True)
    listing = actions.add_parser("list", help="Find your active and recent requests, including a lost request ID")
    listing.add_argument("--page", type=int, default=0, help=f"Older requests, {REQUESTS_PER_PAGE} per page")
    listing.add_argument("--json", action="store_true")
    request = actions.add_parser("request")
    request.add_argument("operation", choices=("command.run", "script.run", "service.restart", "system.reboot"))
    request.add_argument("--unit", help="Exact administrator-registered service name")
    request.add_argument("--script-file", help="Script for script.run; use - to read standard input")
    request.add_argument("--interpreter", choices=SCRIPT_INTERPRETERS, help="Interpreter for script.run, default /bin/bash")
    request.add_argument("--share-output", action="store_true",
                         help="Let this account read the job's output and status; otherwise only approval pages show it")
    request.add_argument("--command", dest="privilege_argv", nargs=argparse.REMAINDER,
                         help="Exact command and arguments; place after --command")
    request.add_argument("--reason", required=True, help="Explain why the operation is needed")
    request.add_argument("--review-window", type=duration, help="Time available for approval, e.g. 2d")
    request.add_argument("--runtime", type=duration, help="Execution budget for command.run or script.run, e.g. 30m")
    request.add_argument("--json", action="store_true")
    for name in ("status", "wait", "cancel", "stop", "logs"):
        sub = actions.add_parser(name, help={"stop": "Stop a running command or script job",
                                             "logs": "Read a job's shared output"}.get(name))
        sub.add_argument("request_id")
        sub.add_argument("--json", action="store_true")
        if name == "wait":
            sub.add_argument("--timeout", type=duration, default=DEFAULT_REQUEST_TTL_SECONDS,
                             help="Local observation budget, default 24h. Use 0 for an immediate check.")
            sub.add_argument("--until", choices=("decision", "completion"), default="completion")
        if name == "logs":
            position = sub.add_mutually_exclusive_group()
            position.add_argument("--offset", type=int, default=0, help="Byte offset to start from")
            position.add_argument("--tail", action="store_true", help="Start from the latest output")
            sub.add_argument("--follow", action="store_true",
                             help="Keep reading until the job finishes; waits for approval first")
            sub.add_argument("--timeout", type=duration, default=DEFAULT_REQUEST_TTL_SECONDS,
                             help="Local budget for --follow, default 24h")
    password = actions.add_parser("password-hash", help="Create an approval password hash on the administrator's device")
    password.add_argument("--username", required=True)
    status = actions.add_parser("admin-status", help="Read owned maintenance requests and safe job diagnostics")
    status.add_argument("--json", action="store_true")


def _local_time(value: object) -> str:
    """Date a record, so an old result is not mistaken for a current one."""
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(value)) if type(value) in {int, float} else "date unavailable"


def _admin_status(args: argparse.Namespace) -> int:
    try:
        result = sanitize_admin_status(exchange({"action": "admin-status"}))
    except (OSError, ValueError, RuntimeError):
        error = "Check broker access and existing request status before submitting work."
        if args.json:
            return write_result(failure("maintenance_status_unavailable", error))
        print(error, file=sys.stderr)
        return 1
    if args.json:
        if result["unit_state"] == "unavailable":
            return write_result(from_report(result, ok=False, issue="maintenance_status_unavailable",
                                            error="The maintenance service status could not be checked"))
        return write_result(success(**result))
    else:
        print("Maintenance service: " + result["unit_state"])
        latest = result["latest"]
        if latest:
            when = _local_time(latest.get("finished") or latest.get("started"))
            print(f"Latest job: {latest.get('action', 'unavailable')} ({latest['status']}, {when})")
            print("Stage: " + STAGE_LABELS.get(latest.get("stage"), "Unavailable"))
            print("Command index: " + str(latest.get("command_index") or "Unavailable"))
            print("Failure: " + FAILURE_LABELS.get(latest.get("failure"), "Unavailable"))
            if setup := latest.get("setup_context"):
                print("Setup phase: " + setup["phase"])
                print("Setup stage: " + (setup["setup_stage"] or "Unavailable"))
                print("Setup step: " + str(setup["step_index"] or "Unavailable"))
                print("Error class: " + (setup["error_type"] or "Unavailable"))
        for request in result["requests"]:
            print(f"{request['id']}: {request['state']} ({request['action']}, requested {_local_time(request.get('created'))})")
    return 1 if result["unit_state"] == "unavailable" else 0


def run_privilege_command(args: argparse.Namespace) -> int:
    action = args.privilege_command
    if action == "admin-status":
        return _admin_status(args)
    sent = False
    try:
        if args.privilege_command == "list":
            if not 0 <= args.page <= MAX_REQUEST_PAGE:
                raise ValueError(f"Page must be between 0 and {MAX_REQUEST_PAGE}")
            listing = exchange({"action": "owned-requests", **({"page": args.page} if args.page else {})})
            records = listing["requests"]
            if args.json:
                return write_result(success(requests=records, page=args.page, more=listing.get("more") is True))
            else:
                for row in records:
                    print(f'{row["id"]}  {row["state"]}  {row["operation"]} {row["target"]}'.rstrip())
                if not records:
                    print("No recent privilege requests." if not args.page else "No older privilege requests.")
                if listing.get("more") is True:
                    print(f"Older requests: basaltw agent privilege list --page {args.page + 1}")
            return 0
        if args.privilege_command == "logs":
            if not ID_PATTERN.fullmatch(args.request_id):
                raise ValueError("Invalid request ID")
            if not 0 <= args.offset < 10**10:
                raise ValueError("Invalid log offset")
            if args.follow and not 0 < args.timeout <= MAX_REQUEST_TTL_SECONDS + MAX_RUNTIME_SECONDS:
                raise ValueError("Follow timeout must be between one second and seven days plus six hours")
            result = _read_log(args.request_id, None if args.tail else args.offset, follow=args.follow,
                               timeout=args.timeout, json_output=args.json)
            timed_out = result.get("issue") == "wait_timeout"
            ok = not timed_out and (not args.follow or result["state"] == "succeeded" and result["complete"])
            notes = (["Output exceeded the log limit; a marker shows where the middle was omitted."] if result["truncated"] else []) + (
                ["Some output could not be written to the log."] if result["incomplete"] else []) + (
                ["No output is stored for this request."] if result["state"] != "unknown" and not result["available"] else [])
            if timed_out:
                resume = " with --tail" if result["next_offset"] is None else f" with --offset {result['next_offset']}"
                notes.append(result["error"] + " Resume" + resume + ".")
            result = from_report(result, ok=ok, issue="request_milestone_failed",
                                 error=f"The job is {result['state']}. Inspect its status before acting again.")
            if args.json:
                return write_result(result)
            for note in notes + ([f"{args.request_id}: {result['state']}"] if args.follow else []):
                print(note, file=sys.stderr)
            return exit_status(result)
        if args.privilege_command == "password-hash":
            from lib.privilege_auth import password_record
            import getpass

            password = getpass.getpass("New approval password: ")
            if password != getpass.getpass("Repeat approval password: "):
                raise ValueError("Passwords do not match")
            print(json.dumps(password_record(args.username, password)))
            return 0
        if args.privilege_command == "request":
            if (args.operation == "service.restart") != bool(args.unit):
                raise ValueError("--unit is required only for service.restart")
            if (args.operation == "command.run") != bool(args.privilege_argv):
                raise ValueError("--command is required only for command.run")
            if (args.operation == "script.run") != bool(args.script_file):
                raise ValueError("--script-file is required only for script.run")
            if args.interpreter and args.operation != "script.run":
                raise ValueError("--interpreter is available for script.run")
            job = args.operation in {"command.run", "script.run"}
            if not job and (args.share_output or args.runtime is not None):
                raise ValueError("--share-output and --runtime are available for command.run and script.run")
            parameters = {}
            if args.unit:
                parameters["unit"] = args.unit
            if args.privilege_argv:
                parameters["argv"] = args.privilege_argv
            if args.script_file:
                parameters.update(script=read_script(args.script_file), interpreter=args.interpreter or "/bin/bash")
            message = {"action": "request", "operation": args.operation, "parameters": parameters, "reason": args.reason}
            if args.review_window is not None:
                if not 30 <= args.review_window <= MAX_REQUEST_TTL_SECONDS:
                    raise ValueError("Review window must be between 30 seconds and 7 days")
                message["review_seconds"] = args.review_window
            if args.runtime is not None:
                parameters["runtime_seconds"] = validate_runtime(args.runtime)
            if args.share_output:
                parameters["output"] = "requester"
            sent = True
            result = exchange(message)
        elif args.privilege_command == "cancel":
            if not ID_PATTERN.fullmatch(args.request_id):
                raise ValueError("Invalid request ID")
            sent = True
            result = exchange({"action": "cancel", "id": args.request_id})
        elif args.privilege_command == "stop":
            if not ID_PATTERN.fullmatch(args.request_id):
                raise ValueError("Invalid request ID")
            sent = True
            result = exchange({"action": "stop", "id": args.request_id})
        elif args.privilege_command == "wait":
            result = _wait_for_request(args.request_id, args.until, args.timeout)
        else:
            if not ID_PATTERN.fullmatch(args.request_id):
                raise ValueError("Invalid request ID")
            result = exchange({"action": "status", "id": args.request_id})
        state = result["state"]
        ok = True
        if action == "cancel":
            ok = state in {"cancelled", "denied", "expired", "invalidated"}
            cancellation = "confirmed" if state == "cancelled" else "already_settled" if ok else "not_confirmed"
            result = {**result, "cancellation": cancellation}
            if not ok:
                result.update(stage="cancel", effect="none")
        if action == "stop":
            ok = state in {"stopping", "failed", "succeeded", "uncertain"}
        if action == "wait":
            decision_states = {*IN_PROGRESS_STATES, "dispatched", "succeeded", "failed", "uncertain"}
            ok = result.get("issue") != "wait_timeout" and state in (decision_states if args.until == "decision"
                                                                    else {"succeeded", "dispatched"})
        result = from_report(result, ok=ok, issue="request_milestone_failed",
                             error=f"The request is {state}. Inspect this request's status before acting again.")
        if args.json:
            return write_result(result)
        else:
            print(f"{result['id']}: {result['state']}")
            for line in _job_lines(result):
                print(line)
            if result.get("review_url"):
                print("Review on your own device: " + result["review_url"])
        return exit_status(result)
    except (OSError, ValueError, EOFError) as exc:
        issue = ("listing_unavailable" if action == "list" else
                 "request_unconfirmed" if isinstance(exc, PrivilegeRequestUnconfirmed) else
                 "request_rejected" if isinstance(exc, PrivilegeRequestRejected) else exception_issue(exc))
        fields = {}
        if action in {"request", "cancel", "stop"}:
            fields.update(stage=action, effect="none" if not sent or isinstance(
                exc, (PrivilegeRequestRejected, PrivilegeBrokerUnavailable)) else "unknown")
        if action in {"status", "wait", "cancel", "stop", "logs"} and ID_PATTERN.fullmatch(args.request_id):
            fields.update(id=args.request_id, state="unknown")
        result = failure(issue, str(exc), **fields)
        if getattr(args, "json", False):
            return write_result(result)
        print(f"Privilege request failed: {exc}", file=sys.stderr)
        return exit_status(result)

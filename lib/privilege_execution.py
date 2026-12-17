"""Bounded execution outside the broker's filesystem and device namespace."""

from __future__ import annotations

from dataclasses import dataclass
import re
import secrets
import unicodedata

COMMAND_HELPER = "/opt/basaltwater/common/service_tools/privilege_command.py"
JOB_HELPER = "/opt/basaltwater/common/service_tools/privilege_job.py"
JOBS_DIR = "/var/lib/basaltwater-privilege-broker/jobs"
JOB_UNIT_PREFIX = "basaltwater-privilege-job-"
COMMAND_TIMEOUT_SECONDS = 15 * 60
MAX_RUNTIME_SECONDS = 6 * 60 * 60
ENVIRONMENT = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C", "HOME": "/"}
JOB_OPERATIONS = frozenset({"command.run", "script.run"})
SCRIPT_INTERPRETERS = ("/bin/sh", "/bin/bash", "/usr/bin/python3")
MAX_SCRIPT_BYTES = 12 * 1024
OUTPUT_MODES = ("private", "requester")
# A job keeps the beginning of its combined output and, past this limit, the
# most recent output. Errors usually appear at either end of a long log.
LOG_HEAD_BYTES = 2 * 1024 * 1024
LOG_TAIL_BYTES = 256 * 1024
MAX_SUMMARY_CHARACTERS = 1000
MAX_SUMMARY_LINES = 12
STOP_GRACE_SECONDS = 20
MAX_RUNNING_JOBS = 4
REQUESTS_PER_PAGE = 20
MAX_REQUEST_PAGE = 9999
JOB_ACTIVE_STATES = frozenset({"running", "stopping"})
JOB_FAILURES = {
    "nonzero_exit": "The program exited with a nonzero status.",
    "signal": "The program was ended by a signal.",
    "timeout": "The runtime limit was reached and the job was stopped.",
    "stopped": "The job was stopped on request.",
    "start_failed": "The program could not be started.",
    "payload_rejected": "The staged job failed validation and did not run.",
    "job_interrupted": "The job ended without recording a result.",
    "executor_unavailable": "The supervised job could not be started.",
    "wait_timeout": "No job outcome was observed within the expected time.",
    "result_invalid": "The job recorded an unreadable result.",
}
_UNSAFE_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Co", "Zl", "Zp"})
_ANSI_ESCAPE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)?|[@-Z\\-_])")


@dataclass(frozen=True)
class ExecutionResult:
    """Safe outcome metadata; never includes privileged stdout or stderr."""
    state: str
    exit_code: int | None = None
    failure: str | None = None


def validate_runtime(seconds: object) -> int:
    if type(seconds) is not int or not 1 <= seconds <= MAX_RUNTIME_SECONDS:
        raise ValueError(f"Runtime must be between 1 and {MAX_RUNTIME_SECONDS} seconds")
    return seconds


def validate_output_mode(value: object) -> str:
    if value not in OUTPUT_MODES:
        raise ValueError("Output sharing must be private or requester")
    return value


def validate_script(script: object) -> str:
    """Accept only text that renders on the review page exactly as it executes.

    Bidirectional and other format controls can reorder what a reviewer sees,
    so only newline and tab are allowed among control and format characters.
    """
    if not isinstance(script, str) or not script.strip():
        raise ValueError("Script must be non-empty text")
    if len(script.encode("utf-8", "surrogatepass")) > MAX_SCRIPT_BYTES:
        raise ValueError(f"Script exceeds {MAX_SCRIPT_BYTES} bytes")
    for character in script:
        if character not in "\n\t" and unicodedata.category(character) in _UNSAFE_CATEGORIES:
            raise ValueError("Script contains control, format or invisible separator characters")
    return script


def sanitize_summary(data: bytes) -> str | None:
    """Reduce a job-written status file to bounded, displayable lines."""
    text = data.decode("utf-8", "replace")
    lines = []
    for line in text.splitlines():
        cleaned = "".join(" " if unicodedata.category(character) in _UNSAFE_CATEGORIES else character
                          for character in line).strip()
        if cleaned:
            lines.append(cleaned)
    summary = "\n".join(lines[-MAX_SUMMARY_LINES:])[-MAX_SUMMARY_CHARACTERS:]
    return summary or None


def sanitize_log_text(data: bytes) -> str:
    """Decode job output for display without terminal or layout control sequences.

    ANSI escape sequences are removed, carriage returns become line breaks and
    other control or format characters become U+FFFD, so a log cannot rewrite
    a terminal or reorder text on a page.
    """
    text = _ANSI_ESCAPE.sub("", data.decode("utf-8", "replace")).replace("\r\n", "\n").replace("\r", "\n")
    return "".join(character if character in "\n\t" or unicodedata.category(character) not in _UNSAFE_CATEGORIES
                   else "\ufffd" for character in text)


def command_executor_argv(runtime: int) -> list[str]:
    """Only fixed helper arguments reach systemd; reviewed argv travels on stdin."""
    return [
        "/usr/bin/systemd-run", "--no-ask-password", "--quiet", "--wait", "--collect", "--pipe",
        "--unit=basaltwater-approved-command-" + secrets.token_hex(16),
        "--property=Type=exec", f"--property=RuntimeMaxSec={validate_runtime(runtime) + 5}",
        "--property=TimeoutStopSec=5", "--property=KillMode=control-group",
        "--property=Restart=no", "--property=NoNewPrivileges=yes", "--property=UMask=0077",
        "--property=MemoryMax=1G", "--property=TasksMax=128",
        "--working-directory=/", "--uid=root", "--",
        "/usr/bin/python3", "-I", COMMAND_HELPER,
    ]


def job_executor_argv(request_id: str, runtime: int) -> list[str]:
    """Start a supervised job without waiting; only its ID crosses argv.

    The helper stops its own process group at the runtime limit and on SIGTERM
    so it can record the outcome. systemd's limits remain a backstop.
    """
    if len(request_id) != 32 or any(character not in "0123456789abcdef" for character in request_id):
        raise ValueError("Invalid job ID")
    return [
        "/usr/bin/systemd-run", "--no-ask-password", "--quiet", "--collect",
        "--unit=" + JOB_UNIT_PREFIX + request_id,
        "--property=Type=exec", f"--property=RuntimeMaxSec={validate_runtime(runtime) + STOP_GRACE_SECONDS + 40}",
        f"--property=TimeoutStopSec={STOP_GRACE_SECONDS + 10}", "--property=KillMode=mixed",
        "--property=Restart=no", "--property=NoNewPrivileges=yes", "--property=UMask=0077",
        "--property=MemoryMax=1G", "--property=TasksMax=128",
        "--working-directory=/", "--uid=root", "--",
        "/usr/bin/python3", "-I", JOB_HELPER, request_id,
    ]

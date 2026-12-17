"""Broker-side control of supervised root jobs: staging, results, logs and stop.

A job directory is created by the broker under its root-only state directory.
The helper writes the combined output log, an optional status file written by
the job itself and a final result. Everything here reads those files without
following links or blocking on special files, because the job runs as root and
can replace them.
"""

from __future__ import annotations

import errno
import os
import stat
import subprocess
import time

from lib.atomic_io import parse_json, read_regular_file, write_json_atomic
from lib.privilege_execution import (
    ENVIRONMENT, JOB_FAILURES, JOB_HELPER, JOB_UNIT_PREFIX, JOBS_DIR, LOG_HEAD_BYTES, LOG_TAIL_BYTES,
    SCRIPT_INTERPRETERS, job_executor_argv, sanitize_summary, validate_runtime, validate_script,
)
from lib.privilege_policy import ID_PATTERN, protected_path, validate_command_argv

PAYLOAD = "payload.json"
LOG = "output.log"
STATUS = "status.txt"
RESULT = "result.json"
SCRIPT = "script"
MAX_PAYLOAD_BYTES = 32 * 1024
MAX_RESULT_BYTES = 16 * 1024
MAX_STATUS_BYTES = 8 * 1024
MAX_LOG_BYTES = LOG_HEAD_BYTES + LOG_TAIL_BYTES + 256
JOB_RETENTION_SECONDS = 30 * 24 * 60 * 60
MAX_RETAINED_JOBS = 40
UNIT_STATES = frozenset({"active", "activating", "deactivating", "inactive", "failed", "reloading"})


def job_payload(plan: dict) -> dict:
    """Return the exact helper payload for an approved job plan."""
    payload = {"argv": validate_command_argv(plan["argv"]),
               "runtime_seconds": validate_runtime(plan["runtime_seconds"])}
    if plan["operation"] == "script.run":
        payload["script"] = plan["parameters"]["script"]
    return validate_job_payload(payload)


def validate_job_payload(value: object) -> dict:
    """Validate the staged payload again inside the root helper."""
    if not isinstance(value, dict) or set(value) - {"script"} != {"argv", "runtime_seconds"}:
        raise ValueError("Invalid job payload")
    argv = validate_command_argv(value["argv"])
    validate_runtime(value["runtime_seconds"])
    if "script" in value:
        validate_script(value["script"])
        if len(argv) != 1 or argv[0] not in SCRIPT_INTERPRETERS:
            raise ValueError("Scripts require one supported interpreter")
    return value


def validate_job_result(value: object) -> dict:
    """Accept only the fixed result fields the helper writes."""
    fields = {"state", "exit_code", "failure", "started", "finished", "log_bytes", "log_truncated",
              "log_incomplete", "summary"}
    if not isinstance(value, dict) or set(value) != fields:
        raise ValueError("Invalid job result")
    if (value["state"] not in ("succeeded", "failed")
            or value["exit_code"] is not None and type(value["exit_code"]) is not int
            or value["failure"] is not None and (not isinstance(value["failure"], str)
                                                 or value["failure"] not in JOB_FAILURES)
            or (value["state"] == "succeeded") != (value["failure"] is None)
            or value["state"] == "succeeded" and value["exit_code"] != 0
            or any(type(value[key]) not in {int, float} or not 0 <= value[key] < 253402300800
                   for key in ("started", "finished"))
            or type(value["log_bytes"]) is not int or value["log_bytes"] < 0
            or type(value["log_truncated"]) is not bool or type(value["log_incomplete"]) is not bool
            or value["summary"] is not None and not isinstance(value["summary"], str)):
        raise ValueError("Invalid job result")
    value["summary"] = sanitize_summary(value["summary"].encode(errors="replace")) if value["summary"] else None
    return value


def utf8_prefix(data: bytes) -> bytes:
    """Drop an incomplete multibyte sequence that a chunk boundary split."""
    for back in range(1, min(4, len(data)) + 1):
        byte = data[-back]
        if byte & 0xC0 == 0x80:
            continue
        need = 1
        if 0xC2 <= byte <= 0xDF:
            need = 2
        elif 0xE0 <= byte <= 0xEF:
            need = 3
        elif 0xF0 <= byte <= 0xF4:
            need = 4
        return data if back >= need else data[:-back]
    return data


def _open_regular(path: str) -> int:
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    if not stat.S_ISREG(os.fstat(descriptor).st_mode):
        os.close(descriptor)
        raise ValueError("Job file is not a regular file")
    return descriptor


class JobStore:
    """Own job directories for the broker; tests inject a temporary root."""

    def __init__(self, root: str = JOBS_DIR, *, run=subprocess.run, protect=protected_path):
        self.root = root
        self.run = run
        self.protect = protect

    def directory(self, request_id: str) -> str:
        if not isinstance(request_id, str) or not ID_PATTERN.fullmatch(request_id):
            raise ValueError("Invalid job ID")
        return os.path.join(self.root, request_id)

    def exists(self, request_id: str) -> bool:
        try:
            return stat.S_ISDIR(os.lstat(self.directory(request_id)).st_mode)
        except FileNotFoundError:
            return False

    def unit(self, request_id: str) -> str:
        self.directory(request_id)
        return JOB_UNIT_PREFIX + request_id + ".service"

    def stage(self, request_id: str, payload: dict) -> str:
        """Create a fresh root-only job directory; an existing one is never reused."""
        directory = self.directory(request_id)
        try:
            os.mkdir(self.root, 0o700)
        except FileExistsError:
            pass
        self.protect(self.root, directory=True)
        os.mkdir(directory, 0o700)
        write_json_atomic(os.path.join(directory, PAYLOAD), payload, indent=None, max_bytes=MAX_PAYLOAD_BYTES)
        return directory

    def start(self, request_id: str, plan: dict) -> dict:
        """Dispatch an approved job. Return safe execution metadata."""
        runtime = plan["runtime_seconds"]
        job = {"unit": self.unit(request_id), "runtime_seconds": runtime,
               "output": plan["parameters"].get("output", "private"), "started": None}
        try:
            self.protect(JOB_HELPER)
            self.stage(request_id, job_payload(plan))
        except (OSError, ValueError, KeyError):
            return {"state": "failed", "exit_code": None, "failure": "executor_unavailable", "job": job}
        job["started"] = time.time()
        try:
            result = self.run(job_executor_argv(request_id, runtime), stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, cwd="/",
                              env=ENVIRONMENT, close_fds=True, timeout=30, check=False)
        except subprocess.TimeoutExpired:
            result = None
        except OSError:
            return {"state": "failed", "exit_code": None, "failure": "executor_unavailable", "job": job}
        if result is None or result.returncode:
            # Losing the client reply does not prove the manager rejected the launch.
            job["launch_unconfirmed_at"] = time.time()
        return {"state": "running", "exit_code": None, "failure": None, "job": job}

    def result(self, request_id: str) -> dict | None:
        if not self.exists(request_id):
            return None
        directory = self.directory(request_id)
        try:
            self.protect(directory, directory=True)
            data = read_regular_file(os.path.join(directory, RESULT), max_bytes=MAX_RESULT_BYTES, label="Job result")
        except FileNotFoundError:
            return None
        return validate_job_result(parse_json(data))

    def unit_state(self, request_id: str) -> str:
        """Read the job unit state; anything unexpected is unavailable, never idle."""
        try:
            result = self.run(["/usr/bin/systemctl", "show", self.unit(request_id), "--all", "--property=ActiveState,Job"],
                              capture_output=True, text=True, timeout=3, check=False, env=ENVIRONMENT)
        except (OSError, subprocess.TimeoutExpired):
            return "unavailable"
        if result.returncode or not isinstance(result.stdout, str):
            return "unavailable"
        properties = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
        state, queued = properties.get("ActiveState"), properties.get("Job")
        if state not in UNIT_STATES or queued is None:
            return "unavailable"
        # A queued start can exist before the unit switches to activating.
        return "activating" if queued not in {"", "0"} and state in {"inactive", "failed"} else state

    def stop(self, request_id: str) -> bool:
        """Ask systemd to stop the job; the helper records it as stopped."""
        try:
            result = self.run(["/usr/bin/systemctl", "--no-ask-password", "--no-block", "stop", "--", self.unit(request_id)],
                              stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              timeout=2, check=False, env=ENVIRONMENT)
        except (OSError, subprocess.TimeoutExpired):
            return False
        return result.returncode == 0

    def summary(self, request_id: str) -> str | None:
        """Read the optional status file, keeping its most recent lines."""
        try:
            directory = self.directory(request_id)
            self.protect(directory, directory=True)
            descriptor = _open_regular(os.path.join(directory, STATUS))
            try:
                size = os.fstat(descriptor).st_size
                data = os.pread(descriptor, MAX_STATUS_BYTES, max(0, size - MAX_STATUS_BYTES))
            finally:
                os.close(descriptor)
        except (OSError, ValueError):
            return None
        return sanitize_summary(data)

    def read_log(self, request_id: str, offset: int, limit: int) -> tuple[bytes, int]:
        """Return up to limit bytes from offset and the current log size."""
        if type(offset) is not int or offset < 0 or type(limit) is not int or not 0 <= limit <= 65536:
            raise ValueError("Invalid log range")
        if not self.exists(request_id):
            return b"", 0
        try:
            directory = self.directory(request_id)
            self.protect(directory, directory=True)
            descriptor = _open_regular(os.path.join(directory, LOG))
        except FileNotFoundError:
            return b"", 0
        try:
            size = min(os.fstat(descriptor).st_size, MAX_LOG_BYTES)
            data = os.pread(descriptor, min(limit, size - offset), offset) if limit and offset < size else b""
        finally:
            os.close(descriptor)
        return data, size

    def prune(self, keep: set[str], now: float | None = None) -> int:
        """Remove old finished job directories; active and listed IDs are kept."""
        now = time.time() if now is None else now
        try:
            names = os.listdir(self.root)
        except FileNotFoundError:
            return 0
        self.protect(self.root, directory=True)
        candidates = []
        for name in names:
            path = os.path.join(self.root, name)
            try:
                info = os.lstat(path)
            except FileNotFoundError:
                continue
            if not ID_PATTERN.fullmatch(name) or not stat.S_ISDIR(info.st_mode):
                continue
            candidates.append((info.st_mtime, name))
        candidates.sort(reverse=True)
        removed = 0
        retained = 0
        for modified, name in candidates:
            if name in keep:
                continue
            retained += 1
            if retained <= MAX_RETAINED_JOBS and now - modified < JOB_RETENTION_SECONDS:
                continue
            directory = self.directory(name)
            self.protect(directory, directory=True)
            for artifact in (PAYLOAD, SCRIPT, STATUS, LOG, RESULT):
                try:
                    os.unlink(os.path.join(directory, artifact))
                except (FileNotFoundError, IsADirectoryError):
                    pass
            try:
                os.rmdir(directory)
            except OSError as exc:
                if exc.errno != errno.ENOTEMPTY:
                    raise
            removed += 1
        return removed

#!/usr/bin/env python3
"""Run one approved privileged command or script and record a bounded log and result.

The broker stages the reviewed payload in a root-only job directory and passes
only the job ID. The program's combined output is kept up to a fixed size (the
beginning and the most recent part). The program may write a short status to
$BASALTWATER_STATUS_FILE; it is shown while the job runs and kept as its
summary. The runtime limit and stop requests end the whole process group.
"""

from __future__ import annotations

import os
import select
import signal
import subprocess
import sys
import time

if __name__ == "__main__" and not __package__:
    sys.path.insert(0, "/opt/basaltwater")

from lib.atomic_io import parse_json, read_regular_file, write_json_atomic
from lib.privilege_execution import (
    ENVIRONMENT, JOBS_DIR, LOG_HEAD_BYTES, LOG_TAIL_BYTES, STOP_GRACE_SECONDS,
)
from lib.privilege_jobs import (
    LOG, MAX_PAYLOAD_BYTES, MAX_RESULT_BYTES, PAYLOAD, RESULT, SCRIPT, STATUS, JobStore, validate_job_payload,
)
from lib.privilege_policy import protected_path

# Output from processes that outlive the main program is read briefly, then
# the remaining group is stopped so the job can finish.
EXIT_DRAIN_SECONDS = 2


class OutputLog:
    """Keep the first LOG_HEAD_BYTES on disk and the most recent output in memory."""

    def __init__(self, descriptor: int):
        self.descriptor = descriptor
        self.written = 0
        self.tail = bytearray()
        self.omitted = 0
        self.incomplete = False

    def _write(self, data: bytes) -> None:
        if self.incomplete:
            return
        try:
            view = memoryview(data)
            while view:
                count = os.write(self.descriptor, view)
                self.written += count
                view = view[count:]
        except OSError:
            # A full disk must not stop the approved job; record the gap.
            self.incomplete = True

    def add(self, data: bytes) -> None:
        room = LOG_HEAD_BYTES - self.written
        if room > 0 and not self.tail:
            self._write(data[:room])
            data = data[room:]
        if data:
            self.tail.extend(data)
            excess = len(self.tail) - LOG_TAIL_BYTES
            if excess > 0:
                self.omitted += excess
                del self.tail[:excess]

    def finish(self) -> None:
        if self.omitted:
            self._write(f"\n[basaltwater: {self.omitted} bytes of output omitted]\n".encode())
        if self.tail:
            self._write(bytes(self.tail))
        try:
            os.fsync(self.descriptor)
        except OSError:
            self.incomplete = True


def _signal_group(process: subprocess.Popen, signum: int) -> None:
    try:
        os.killpg(process.pid, signum)
    except (ProcessLookupError, PermissionError):
        pass


def supervise(process: subprocess.Popen, output: OutputLog, runtime: int, stop_requested) -> str | None:
    """Collect output until the program ends; return timeout, stopped or None."""
    descriptor = process.stdout.fileno()
    deadline = time.monotonic() + runtime
    reason = None
    kill_at = None
    exited_at = None
    eof = False
    while True:
        now = time.monotonic()
        if exited_at is None and process.poll() is not None:
            exited_at = now
        stopping = stop_requested()
        if exited_at is None and reason is None and (stopping or now >= deadline):
            reason = "stopped" if stopping else "timeout"
            _signal_group(process, signal.SIGTERM)
            kill_at = now + STOP_GRACE_SECONDS
        if kill_at is not None and now >= kill_at:
            _signal_group(process, signal.SIGKILL)
            kill_at = None
        if exited_at is not None and (eof or now - exited_at >= EXIT_DRAIN_SECONDS):
            break
        if eof:
            try:
                process.wait(timeout=0.25)
            except subprocess.TimeoutExpired:
                pass
            continue
        ready, _, _ = select.select([descriptor], [], [], 0.25)
        if ready:
            data = os.read(descriptor, 65536)
            if data:
                output.add(data)
            else:
                eof = True
    return reason


def _result(state: str, exit_code: int | None, failure: str | None, started: float,
            output: OutputLog | None, summary: str | None) -> dict:
    return {"state": state, "exit_code": exit_code, "failure": failure, "started": started,
            "finished": time.time(), "log_bytes": output.written if output else 0,
            "log_truncated": bool(output and output.omitted),
            "log_incomplete": bool(output and output.incomplete), "summary": summary}


def run_job(request_id: str, root: str = JOBS_DIR, *, protect=protected_path) -> int:
    """Execute a staged job once; the directory's result marks it consumed."""
    store = JobStore(root, protect=protect)
    directory = store.directory(request_id)
    protect(directory, directory=True)
    result_path = os.path.join(directory, RESULT)
    if os.path.lexists(result_path) or os.path.lexists(os.path.join(directory, LOG)):
        return 125
    started = time.time()
    try:
        payload = validate_job_payload(parse_json(read_regular_file(
            os.path.join(directory, PAYLOAD), max_bytes=MAX_PAYLOAD_BYTES, label="Job payload")))
    except (OSError, ValueError):
        write_json_atomic(result_path, _result("failed", None, "payload_rejected", started, None, None), mode=0o600)
        return 125
    log_descriptor = os.open(os.path.join(directory, LOG),
                             os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    output = OutputLog(log_descriptor)
    stopping = False

    def request_stop(_signum, _frame):
        nonlocal stopping
        stopping = True

    previous = signal.signal(signal.SIGTERM, request_stop)
    environment = {**ENVIRONMENT, "BASALTWATER_JOB_ID": request_id,
                   "BASALTWATER_STATUS_FILE": os.path.join(directory, STATUS)}
    try:
        argv = list(payload["argv"])
        try:
            if "script" in payload:
                script_path = os.path.join(directory, SCRIPT)
                descriptor = os.open(script_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
                with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                    stream.write(payload["script"])
                argv.append(script_path)
            if stopping:
                write_json_atomic(result_path, _result("failed", None, "stopped", started, output, None))
                return 1
            process = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                       stderr=subprocess.STDOUT, cwd="/", env=environment,
                                       close_fds=True, start_new_session=True)
        except OSError as exc:
            output.add(f"[basaltwater: could not start {argv[0]}: {exc.strerror or 'unavailable'}]\n".encode())
            record = _result("failed", 127, "start_failed", started, output, None)
        else:
            with process:
                try:
                    reason = supervise(process, output, payload["runtime_seconds"], lambda: stopping)
                finally:
                    _signal_group(process, signal.SIGKILL)
            code = process.returncode
            exit_code = 128 - code if code < 0 else code
            failure = reason or (None if code == 0 else "signal" if code < 0 else "nonzero_exit")
            try:
                summary = store.summary(request_id)
            except (OSError, ValueError):
                summary = None
            record = _result("failed" if failure else "succeeded", exit_code, failure, started, output, summary)
        output.finish()
        record.update(log_bytes=output.written, log_truncated=bool(output.omitted), log_incomplete=output.incomplete)
        write_json_atomic(result_path, record, max_bytes=MAX_RESULT_BYTES)
    finally:
        os.close(log_descriptor)
        signal.signal(signal.SIGTERM, previous)
    return 0 if record["state"] == "succeeded" else 1


def main() -> int:
    if os.geteuid() != 0 or len(sys.argv) != 2:
        return 125
    os.umask(0o077)
    try:
        return run_job(sys.argv[1])
    except (OSError, ValueError):
        return 125


if __name__ == "__main__":
    raise SystemExit(main())

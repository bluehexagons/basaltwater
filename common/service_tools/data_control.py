#!/usr/bin/env python3
"""Socket-activated dispatcher for reviewed scrub recovery."""

from __future__ import annotations

import argparse
import json
import os
import socket
import struct
import subprocess
import sys
import threading
import time

if __name__ == "__main__" and not __package__:
    sys.path.insert(0, "/opt/basaltwater")

from common.service_tools.data_job import job_recorded, job_status, stage_data_job
from common.service_tools.data_compare import compare
from lib.data_actions import DATA_HELPER, data_dispatch_argv, read_data_message, validate_data_action
from lib.data_preview import COMPARE_REPLY_BYTES
from lib.privilege_execution import ENVIRONMENT
from lib.privilege_policy import protected_path
from sync.routine_job import _unit_state as routine_unit_state

START_TIMEOUT = 3


class WorkerStartUnconfirmed(RuntimeError):
    """The dispatch did not establish a recorded worker start."""


def snapshot() -> dict:
    result = job_status()
    result["other_active"] = routine_unit_state() in {"active", "activating", "deactivating"}
    try:
        protected_path(DATA_HELPER)
    except (OSError, ValueError):
        result["available"] = False
    return result


def dispatch(message: object) -> dict:
    if message == {"action": "data-status"}:
        return snapshot()
    if not isinstance(message, dict) or set(message) != {"action", "parameters"} or message["action"] != "data-submit":
        raise ValueError("Unsupported recovery request")
    parameters = validate_data_action(message["parameters"])
    status = snapshot()
    if not status["available"] or status["blocked"] or status["other_active"] or status["unit_state"] not in {"inactive", "failed"}:
        raise ValueError("The recovery worker is busy or unavailable")
    job_id = parameters["job_id"]
    if status["latest"].get("parameters", {}).get("job_id") == job_id:
        raise ValueError("This recovery job was already recorded")
    stage_data_job(parameters)
    deadline = time.monotonic() + START_TIMEOUT
    subprocess.run(data_dispatch_argv(parameters), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                   cwd="/", env=ENVIRONMENT, timeout=START_TIMEOUT, check=True)
    # Type=exec establishes that Python started. The exact job record
    # establishes that the helper loaded its payload and claimed this job.
    while not job_recorded(job_id):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise WorkerStartUnconfirmed(
                "The worker did not record this job before the start deadline. Check Recovery activity and the service journal before reviewing again."
            )
        time.sleep(min(0.05, remaining))
    return {"job_id": job_id}


def handle(connection: socket.socket, allowed_uid: int, previews: threading.BoundedSemaphore) -> None:
    connection.settimeout(2)
    try:
        _, uid, _ = struct.unpack("3i", connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        if uid != allowed_uid:
            raise PermissionError("Unauthorized recovery peer")
        with connection.makefile("rb") as stream:
            message = read_data_message(stream)
        if isinstance(message, dict) and set(message) == {"action", "parameters"} and message["action"] == "data-compare":
            _start_comparison(connection, message["parameters"], previews)
            return
        result = dispatch(message)
        response = {"ok": True, "result": result}
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, RecursionError) as exc:
        error = (str(exc) if isinstance(exc, WorkerStartUnconfirmed)
                 else "Recovery service could not confirm the request. Check Recovery activity and the service journal before reviewing again.")
        response = {"ok": False, "error": error}
        print(error, file=sys.stderr)
    try:
        connection.sendall((json.dumps(response) + "\n").encode())
    except OSError:
        pass


def _send_comparison(connection: socket.socket, parameters: dict) -> None:
    sent = False
    try:
        with compare(parameters) as (result, descriptors):
            response = (json.dumps({"ok": True, "result": result}) + "\n").encode()
            if len(response) > COMPARE_REPLY_BYTES:
                raise ValueError("Comparison response exceeds its limit")
            if descriptors:
                socket.send_fds(connection, [b"P"], descriptors)
            else:
                connection.sendall(b"P")
            sent = True
            connection.sendall(response)
    except (OSError, ValueError, RuntimeError, RecursionError):
        if not sent:
            try:
                connection.sendall(b'P{"ok":false}\n')
            except OSError:
                pass


def _start_comparison(connection: socket.socket, parameters: dict, previews: threading.BoundedSemaphore) -> None:
    # A slow or stalled storage read must not delay recovery status or submission.
    if not previews.acquire(blocking=False):
        connection.sendall(b'P{"ok":false,"busy":true}\n')
        return

    def run(peer: socket.socket) -> None:
        try:
            with peer:
                _send_comparison(peer, parameters)
        finally:
            previews.release()

    peer = None
    try:
        peer = connection.dup()
        peer.settimeout(2)
        threading.Thread(target=run, args=(peer,), daemon=True).start()
    except (OSError, RuntimeError):
        if peer is not None:
            peer.close()
        previews.release()
        raise


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--uid", type=int, required=True)
    args = parser.parse_args()
    if (os.geteuid() != 0 or args.uid <= 0 or os.environ.get("LISTEN_PID") != str(os.getpid())
            or os.environ.get("LISTEN_FDS") != "1"):
        raise SystemExit("Recovery control requires a root service with one systemd listener and a non-root panel UID")
    os.umask(0o077)
    previews = threading.BoundedSemaphore(2)
    with socket.socket(fileno=3) as listener:
        while True:
            connection, _ = listener.accept()
            with connection:
                handle(connection, args.uid, previews)


if __name__ == "__main__":
    main()

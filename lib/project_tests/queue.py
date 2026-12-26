"""One foreground Linux test owner per account, with private FIFO receipts."""

from __future__ import annotations

from contextlib import contextmanager
import ctypes
import fcntl
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
import uuid

from lib.agent.resources import inspect_compute_summary
from lib.agent.task_context import private_directory, private_json
from lib.atomic_io import write_json_atomic
from lib.project_tests.checkouts import git
from lib.streamed_process import run_streamed

ACTIVE = {"queued", "running", "cleanup-uncertain"}
FINISHED = {"passed", "failed", "reused", "interrupted"}
IDENTIFIER = re.compile("[0-9a-f]{32}")


def store() -> Path:
    home = Path.home()
    return private_directory(str(home), home / ".local/state/basaltwater/project-tests", create=True)


def boot() -> str:
    return str(uuid.UUID(Path("/proc/sys/kernel/random/boot_id").read_text().strip()))


@contextmanager
def guard(root: Path):
    with (root / "guard").open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def claim(handle) -> bool:
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False


def publish(record: dict, **fields) -> None:
    record.update(fields)
    write_json_atomic(record["report"], record, max_bytes=1024 * 1024)


def read(root: Path, identifier: str) -> dict:
    if not IDENTIFIER.fullmatch(identifier):
        raise ValueError("Expected a 32-character run ID")
    directory = private_directory(str(root), root / identifier)
    path = directory / "report.json"
    record = private_json(path, max_bytes=1024 * 1024)
    if (record.get("id") != identifier or record.get("report") != str(path)
            or record.get("state") not in ACTIVE | FINISHED or not isinstance(record.get("ticket"), int)):
        raise ValueError(f"Invalid test record {path}")
    if record["state"] in ACTIVE:
        if not record.get("boot"):
            raise ValueError(f"Missing boot identity in {path}")
        with (directory / "owner").open("r") as owner:
            if claim(owner):
                # The owner could have published and closed between the
                # first atomic read and our lock acquisition.
                record = private_json(path, max_bytes=1024 * 1024)
                if record.get("state") in FINISHED:
                    return record
                # A lost waiter had no child. A lost runner may have detached
                # workers, even if its PID or its process group no longer exists.
                if record["state"] == "queued" or record["boot"] != boot():
                    publish(record, state="interrupted", finished=time.time())
                elif record["state"] != "cleanup-uncertain":
                    publish(record, state="cleanup-uncertain")
    return record


def records(root: Path) -> list[dict]:
    return sorted((read(root, p.name) for p in root.iterdir() if IDENTIFIER.fullmatch(p.name)),
                  key=lambda row: row["ticket"])


def wait(root: Path, identifier: str, seconds: int) -> dict:
    deadline = time.monotonic() + seconds
    while True:
        with guard(root):
            row = read(root, identifier)
        if row["state"] != "queued" and row["state"] != "running":
            return row
        if time.monotonic() >= deadline:
            return {**row, "issue": "wait_timeout", "error": "Run still active. Wait again with the same ID."}
        time.sleep(0.25)


class CapacityBusy(RuntimeError):
    """Temporary shortage. Keep the current FIFO position while waiting."""


def headroom(root: Path) -> dict:
    summary = inspect_compute_summary()
    available = [summary.get(k) for k in ("memory_available_bytes", "cgroup_memory_headroom_bytes")]
    if any(n is not None and n < 512 * 1024**2 for n in available):
        raise CapacityBusy("Less than 512 MiB of memory headroom for a serial test")
    if shutil.disk_usage(root).free < 512 * 1024**2:
        raise CapacityBusy("Less than 512 MiB free for evidence")
    return summary


def logged(command: list[str], log: Path, *, cwd: Path, env: dict, timeout: int,
           input_data: bytes | None = None) -> int:
    """Retain a bounded log and terminate the command group on errors."""
    with log.open("xb") as stream:
        def write(line: str) -> None:
            if stream.tell() + len(line.encode()) > 16 * 1024**2:
                raise RuntimeError(f"Test output exceeded 16 MiB in {log}")
            stream.write(line.encode())
            stream.flush()

        return run_streamed(command, cwd=str(cwd), env=env, timeout=timeout, input_data=input_data,
                            on_output=write, cleanup_group_on_exit=True)


def adopt_children() -> None:
    # Linux PR_SET_CHILD_SUBREAPER. This CLI owns only this one foreground
    # run. Orphans (including a detached game worker) must drain before release.
    if ctypes.CDLL(None, use_errno=True).prctl(36, 1, 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "Cannot supervise test descendants")


def drain() -> None:
    while True:
        try:
            os.waitpid(-1, 0)
        except ChildProcessError:
            return


def submit(root: Path, game: Path, kind: str, execute, *, timeout: int) -> dict:
    identifier = uuid.uuid4().hex
    directory = root / identifier
    deadline = time.monotonic() + timeout
    with guard(root):
        history = records(root)
        # Only prune settled receipts, newest 20 always retained.
        for old in [row for row in history if row["state"] in FINISHED][:-20]:
            shutil.rmtree(root / old["id"])
        staging = root / (".pending-" + identifier)
        staging.mkdir(mode=0o700)
        owner = (staging / "owner").open("x")
        if not claim(owner):
            raise RuntimeError("Could not claim fresh test receipt")
        row = dict(id=identifier, kind=kind, game=str(game), report=str(directory / "report.json"),
                   ticket=history[-1]["ticket"] + 1 if history else 1, state="queued", boot=boot(),
                   pid=os.getpid(), start_ticks=Path("/proc/self/stat").read_text().rsplit(")", 1)[1].split()[19],
                   created=time.time())
        try:
            write_json_atomic(str(staging / "report.json"), row)
            staging.rename(directory)
        except BaseException:
            owner.close()
            raise
    with owner:
        print(f"Queued {identifier}  {row['report']}", file=sys.stderr, flush=True)
        try:
            common = Path(git(game, "rev-parse", "--path-format=absolute", "--git-common-dir"))
            with (common / "antistatic-tests.lock").open("a") as lock:
                while True:
                    with guard(root):
                        history = records(root)
                        active = [r for r in history if r["state"] in ACTIVE]
                        if active[0]["state"] == "cleanup-uncertain":
                            raise RuntimeError(f"Check descendants of {active[0]['id']} before retrying")
                        first = active[0]["id"] == identifier
                    if first:
                        try:
                            capacity = headroom(root)
                        except CapacityBusy as exc:
                            reason = str(exc)
                        else:
                            if claim(lock):
                                adopt_children()
                                publish(row, state="running", started=time.time(), waiting_for=None, capacity=capacity)
                                break
                            reason = "standalone game lock"
                    else:
                        reason = active[0]["id"]
                    if reason != row.get("waiting_for"):
                        publish(row, waiting_for=reason)
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError(f"Timed out waiting for {reason}")
                    time.sleep(min(remaining, 0.5 if first else 0.25))
                try:
                    result = execute(directory, row, history)
                except KeyboardInterrupt:
                    # Only settle a cancelled run after the same descendant
                    # drain as a normal exit. Losing the owner still fails closed.
                    result = {"state": "interrupted", "error": "Interrupted by the caller"}
                finally:
                    drain()
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            started = "started" in row
            result = {"state": "failed", "error": str(exc), "stage": "execute" if started else "queue",
                      "effect": "unknown" if started else "none"}
        publish(row, **result, finished=time.time())
        return row

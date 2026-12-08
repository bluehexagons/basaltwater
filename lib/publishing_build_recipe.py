"""Run a publishing export recipe and report its builder-side state."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import suppress
import fcntl
from pathlib import Path
import sys
from threading import Event, Thread
import time
from uuid import uuid4

from lib.atomic_io import write_json_atomic
from lib.publishing_archive import archive_directory
from lib.publishing_artifacts import checked_directory, complete_record, relative_path
from lib.publishing_build_reports import ACTIVE, write_latest_report
from lib.publishing_github import ReleaseImportError
from lib.publishing_handoff import filesystem, submit_export
from lib.publishing_store import file_lock, identifier
from lib.release_management import validate_release_tag
from lib.remote_utils import CommandTimeoutError
from lib.setup_directories import directory_fd
from lib.streamed_process import run_streamed


class BuildRecipeFailure(ReleaseImportError):
    def __init__(self, job: str, issue: str, message: str, *, stage: str = "build", exit_code: int | None = None):
        super().__init__(message)
        self.job = job
        self.issue = issue
        self.stage = stage
        self.exit_code = exit_code


def build_and_submit(export: str, inbox: str, stream: str, version: str, command: list[str], *, timeout: int) -> dict:
    stream = identifier(stream)
    version = validate_release_tag(version)
    inbox = archive_directory(inbox)
    export = archive_directory(export)

    def write(report: dict) -> None:
        with directory_fd(inbox) as fd:
            if filesystem(fd) not in {"cifs", "smb3", "smb2"}:
                raise ReleaseImportError("The publishing inbox is not mounted.")
            write_json_atomic(f"/proc/self/fd/{fd}/build-status-{report['job']}.json", report)

    return _run_recipe(stream, version, command, timeout, write, "packaging", "submitted",
                       lambda build: submit_export(export, inbox, stream, version, build=build))


def build_and_complete(repository: str, export: str, version: str, command: list[str], *,
                       record: str, timeout: int) -> dict:
    root = checked_directory(repository)
    export, record = relative_path(export), relative_path(record)
    version = validate_release_tag(version)
    target = root / record
    if target.is_relative_to(root / export):
        raise ValueError("The completion record must stay outside the export directory.")
    name = target.name + ".build-status.json"

    def write(report: dict) -> None:
        with directory_fd(str(target.parent)) as fd:
            fcntl.flock(fd, fcntl.LOCK_EX)
            write_latest_report(fd, name, report)

    _validate_command(command, timeout)
    with directory_fd(str(target.parent), create=True, mode=0o700) as fd:
        # Hold a separate lock for the lifetime of the recipe. The status
        # writer can still acquire and release its short directory lock.
        with file_lock(Path(f"/proc/self/fd/{fd}") / (target.name + ".build.lock")):
            return _run_recipe("local", version, command, timeout, write, "recording", "completed",
                               lambda _: complete_record(str(root), export, version, record))


def _validate_command(command: list[str], timeout: int) -> None:
    if not command or not command[0] or not 1 <= timeout <= 86400:
        raise ValueError("Supply a build command after -- and a timeout of 1–86400 seconds.")


def _console(message: str, *, end: str = "\n") -> None:
    with suppress(BrokenPipeError):
        print(message, file=sys.stderr, end=end, flush=True)


def _run_recipe(stream: str, version: str, command: list[str], timeout: int, write: Callable[[dict], None],
                finishing: str, success: str, complete: Callable[[dict], dict]) -> dict:
    _validate_command(command, timeout)
    job = uuid4().hex
    started = time.time()
    phase = "building"
    changed = Event()
    reported = Event()

    def report() -> None:
        warned = False
        while True:
            changed.clear()
            observed = phase
            try:
                write({"schema": 1, "job": job, "stream": stream, "version": version, "state": observed,
                       "started": started, "updated": max(started, time.time())})
            except (OSError, ValueError, RuntimeError):
                if not warned:
                    _console("Could not write build status. Check the build status directory or SMB inbox.")
                    warned = True
            if observed not in ACTIVE:
                reported.set()
                return
            changed.wait(20)

    Thread(target=report, name="publishing-build-report", daemon=True).start()
    try:
        _console(f"Building {stream} {version} ({job})")

        def output(line: str) -> None:
            _console(line, end="")

        code = run_streamed(command, timeout=timeout, on_output=output, cleanup_group_on_exit=True)
        if code:
            raise BuildRecipeFailure(job, "build_failed", f"The build command exited with status {code}. See the builder output.",
                                     exit_code=code)
        phase = finishing
        changed.set()
        label = "Packaging and sending" if finishing == "packaging" else "Recording completed export"
        _console(f"{label} for {version}")
        result = complete({"job": job, "started": started})
        phase = success
        return {**result, "build_job": job}
    except KeyboardInterrupt:
        stage = "completion" if phase == finishing else "build"
        phase = "cancelled"
        raise BuildRecipeFailure(job, "build_cancelled", "The build was interrupted.", stage=stage) from None
    except CommandTimeoutError:
        phase = "failed"
        raise BuildRecipeFailure(job, "wait_timeout", "The build exceeded its recipe timeout.") from None
    except BuildRecipeFailure:
        phase = "failed"
        raise
    except (OSError, RuntimeError, ValueError) as exc:
        stage = "completion" if phase == finishing else "build"
        phase = "failed"
        message = (str(exc) if isinstance(exc, ReleaseImportError) else
                   "Could not register or submit the completed export. Check the export and storage."
                   if stage == "completion" else "Could not start or monitor the build command.")
        raise BuildRecipeFailure(job, "publishing_failed", message, stage=stage) from None
    except BaseException:
        phase = "failed"
        raise
    finally:
        changed.set()
        if not reported.wait(5):
            _console("Build status is still waiting on storage.")

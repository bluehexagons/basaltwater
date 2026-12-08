"""Run a publishing export recipe and report its builder-side state."""

from __future__ import annotations

from collections.abc import Callable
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
from lib.publishing_store import identifier
from lib.release_management import validate_release_tag
from lib.setup_directories import directory_fd
from lib.streamed_process import run_streamed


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
        raise ReleaseImportError("The completion record must stay outside the export directory.")
    name = target.name + ".build-status.json"

    def write(report: dict) -> None:
        with directory_fd(str(target.parent), create=True, mode=0o700) as fd:
            fcntl.flock(fd, fcntl.LOCK_EX)
            write_latest_report(fd, name, report)

    return _run_recipe("local", version, command, timeout, write, "recording", "completed",
                       lambda _: complete_record(str(root), export, version, record))


def _run_recipe(stream: str, version: str, command: list[str], timeout: int, write: Callable[[dict], None],
                finishing: str, success: str, complete: Callable[[dict], dict]) -> dict:
    if not command or not 1 <= timeout <= 86400:
        raise ReleaseImportError("Supply a build command after -- and a timeout of 1–86400 seconds.")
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
                    print("Could not write build status. Check the build status directory or SMB inbox.", file=sys.stderr, flush=True)
                    warned = True
            if observed not in ACTIVE:
                reported.set()
                return
            changed.wait(20)

    Thread(target=report, name="publishing-build-report", daemon=True).start()
    try:
        print(f"Building {stream} {version} ({job})", file=sys.stderr, flush=True)

        def output(line: str) -> None:
            print(line, file=sys.stderr, end="", flush=True)

        code = run_streamed(command, timeout=timeout, on_output=output, cleanup_group_on_exit=True)
        if code:
            raise ReleaseImportError(f"The build command exited with status {code}. See the builder output.")
        phase = finishing
        changed.set()
        label = "Packaging and sending" if finishing == "packaging" else "Recording completed export"
        print(f"{label} for {version}", file=sys.stderr, flush=True)
        result = complete({"job": job, "started": started})
        phase = success
        return {**result, "build_job": job}
    except KeyboardInterrupt:
        phase = "cancelled"
        raise
    except BaseException:
        phase = "failed"
        raise
    finally:
        changed.set()
        if not reported.wait(5):
            print("Build status is still waiting on storage.", file=sys.stderr, flush=True)

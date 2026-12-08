"""Detached publishing and preparation workers."""

from __future__ import annotations

import argparse
from collections.abc import Iterator
from contextlib import ExitStack
import json
import os
from pathlib import Path
import re
import selectors
import signal
import subprocess
import time

from lib.atomic_io import write_text_atomic
from lib.publishing import PROVIDERS, Publishing, steam_depots
from lib.publishing_archive import archive_backed, clear_workspace, unpack_archive, unpack_depots, unpack_retained_release
from lib.publishing_artifacts import scan
from lib.publishing_auth import credential_paths, environment, executable
from lib.publishing_github import ReleaseImportError
from lib.publishing_itch import assigned_build_id, follow_uploaded_build
from lib.publishing_preparation import allow_separate_preparation_worker, work_preparations
from lib.publishing_release_storage import RetainedArchiveError
from lib.publishing_store import digest, file_lock, now, private_directory


def upload_command(publishing: Publishing, run: dict, artifact: dict) -> list[str]:
    project = run["project_config"]
    service = project["provider"]
    binary = executable(service, publishing.home)
    native = credential_paths(service, publishing.home)
    if service == "butler":
        if not native.is_file():
            raise RuntimeError("Sign in to itch.io first")
        command = [binary, "-i", str(native), "--json", "push", artifact["snapshot"], project["target"],
                   "--userversion", artifact["build_id"]]
        if project.get("hidden"):
            command.append("--hidden")
        return command
    directory = private_directory(Path(artifact["snapshot"]).parent / "steam" if archive_backed(artifact)
                                  else publishing.store.root / "run-files" / run["id"])
    # All paths are generated local paths; VDF escaping is stricter than shell
    # quoting. No user-supplied VDF or SetLive is ever accepted.
    def quote(value: str) -> str:
        if any(c in value for c in '\\"\r\n'):
            raise ValueError("Unsafe VDF path")
        return '"' + value + '"'
    output = private_directory(directory / "output")
    mappings = []
    grouped = bool(project.get("extra_depots"))
    for depot_id in steam_depots(project):
        depot = directory / (f"depot-{depot_id}.vdf" if grouped else "depot.vdf")
        content = str(Path(artifact["snapshot"]) / depot_id) if grouped else artifact["snapshot"]
        write_text_atomic(str(depot), '"DepotBuild" { "DepotID" ' + quote(depot_id) +
                          ' "ContentRoot" ' + quote(content) +
                          ' "FileMapping" { "LocalPath" "*" "DepotPath" "." "Recursive" "1" } }\n', mode=0o600)
        mappings.append(quote(depot_id) + " " + quote(str(depot)))
    app = directory / "app.vdf"
    write_text_atomic(str(app), '"AppBuild" { "AppID" ' + quote(project["target"]) + ' "Desc" ' + quote(run["id"]) +
                      ' "BuildOutput" ' + quote(str(output)) + ' "ContentRoot" ' + quote(artifact["snapshot"]) +
                      ' "Depots" { ' + " ".join(mappings) + ' } }\n', mode=0o600)
    return [binary, "+login", project["username"], "+run_app_build", str(app), "+quit"]


def receipt(output: str, service: str, *, destination: str = "") -> str:
    if service == "butler":
        for line in output.splitlines():
            try:
                value = json.loads(line)
            except ValueError:
                continue
            result = value.get("value", {}) if isinstance(value, dict) and value.get("type") == "result" else {}
            if isinstance(result, dict) and type(result.get("buildId")) is int and result["buildId"] > 0:
                channel = destination.partition(":")[2]
                if not (result.get("dryRun") or result.get("skipped")) and (not channel or result.get("channel", channel) == channel):
                    return str(result["buildId"])
    else:
        for match in re.finditer(r"Successfully finished AppID ([0-9]+) build \(BuildID ([0-9]+)\)", output, re.IGNORECASE):
            if (not destination or match[1] == destination) and int(match[2]) > 0:
                return match[2]
    return ""


def _butler_assignments(tail: bytearray, chunk: bytes, truncated: bool, channel: str) -> Iterator[str]:
    # Use the existing bounded tail for the incomplete line across reads.
    # Ignore a cut-off initial line when the tail no longer contains its start.
    line_start = tail.rfind(b"\n") + 1
    lines = (bytes(tail[line_start:]) + chunk).split(b"\n")[:-1]
    if not line_start and truncated:
        lines = lines[1:]
    for line in lines:
        build_id = assigned_build_id(line, channel)
        if build_id:
            yield build_id


def _save_assignment(publishing: Publishing, run_id: str, build_id: str) -> None:
    with publishing.store.transaction() as db:
        run = publishing.store.get(db, "runs", run_id)
        run["itch_assigned_build_id"] = build_id
        publishing.store.put(db, "runs", run)


def execute(publishing: Publishing, run: dict, command: list[str], *, timeout: float = 21600, lease_fd: int | None = None) -> dict:
    """Never store raw output; failed post-dispatch outcomes are ambiguous."""
    output = bytearray()
    started = time.monotonic()
    received = 0
    stopped = False
    service = run["project_config"]["provider"]
    destination = run["project_config"]["target"]
    channel = destination.partition(":")[2] if service == "butler" else ""
    assignment = None
    with subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          env=environment(publishing.home), cwd=str(publishing.home), umask=0o077, start_new_session=True,
                          pass_fds=() if lease_fd is None else (lease_fd,)) as process:
        try:
            assert process.stdout is not None
            with selectors.DefaultSelector() as selector:
                selector.register(process.stdout, selectors.EVENT_READ)
                while process.poll() is None or selector.get_map():
                    with publishing.store.transaction() as db:
                        current = publishing.store.get(db, "runs", run["id"])
                    if current.get("cancel_requested") or time.monotonic() - started >= timeout or received > 16 * 1024 * 1024:
                        stopped = True
                        break
                    for key, _ in selector.select(timeout=0.5):
                        chunk = os.read(key.fd, 4096)
                        if not chunk:
                            selector.unregister(key.fileobj)
                        if channel and assignment != "" and b"\n" in chunk:
                            for build_id in _butler_assignments(output, chunk, received > len(output), channel):
                                if build_id == assignment:
                                    continue
                                assignment = build_id if assignment is None else ""
                                _save_assignment(publishing, run["id"], assignment)
                                if not assignment:
                                    break
                        received += len(chunk)
                        output.extend(chunk)
                        del output[:-65536]
            if stopped:
                os.killpg(process.pid, signal.SIGKILL)
            code = process.wait(timeout=5)
        finally:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
    text = output.decode("utf-8", errors="replace")
    completed = code == 0 and not stopped
    reported = receipt(text, service, destination=destination) if completed or assignment else ""
    if reported and assignment is not None and assignment != reported:
        if assignment:
            _save_assignment(publishing, run["id"], "")
        reported = ""
    build_id = reported if completed else ""
    auth_failed = any(phrase in text.lower() for phrase in ("invalid password", "no credentials", "not logged", "login failure", "steam guard", "access denied"))
    return {"state": "uploaded" if build_id else "uploaded-unverified" if completed else "unknown",
            "receipt": build_id, "exit_code": code, "finished": now(), "needs_login": auth_failed,
            "message": "Upload completed" if build_id else "Inspect the provider before retrying; the outcome needs reconciliation"}


def work(publishing: Publishing, *, queue: str = "all") -> None:
    if os.geteuid() == 0:
        raise RuntimeError("Publishing workers require a non-root account")
    if queue in {"dispatch", "all"}:
        _dispatch(publishing)
    if queue in {"preparation", "all"}:
        work_preparations(publishing)


def _dispatch(publishing: Publishing) -> None:
    root = private_directory(publishing.store.root)
    with file_lock(root / "worker.lock"):
        allow_separate_preparation_worker(publishing)
        # Holding the supervisor lease proves prior supervisors have stopped.
        # A running record is never reset to queued after a crash.
        with publishing.store.transaction() as db:
            for run in publishing.store.records(db, "runs"):
                if run["state"] == "running":
                    run.update(state="unknown", message="Supervisor interrupted; reconcile before retrying", finished=now())
                    publishing.store.put(db, "runs", run)
                    if run.get("release"):
                        release = publishing.store.get(db, "releases", run["release"])
                        release["state"] = "unknown"
                        publishing.store.put(db, "releases", release)
        # A native child inherits the provider lease. Reclaim staging left by
        # an interrupted supervisor only after that child has released it.
        for service in PROVIDERS:
            try:
                with file_lock(root / (service + ".lock")):
                    clear_workspace(root / "archive-work" / service)
            except (OSError, RuntimeError, ValueError):
                continue
        while True:
            with publishing.store.transaction() as db:
                queued = [run for run in publishing.store.records(db, "runs") if run["state"] == "queued"]
            if not queued:
                return
            progress = False
            for saved in reversed(queued):
                try:
                    service = saved["project_config"]["provider"]
                    with file_lock(root / (service + ".lock")) as lease_fd, ExitStack() as workspace:
                        snapshot_ok = False
                        needs_restore = False
                        payload = None
                        source_failure = "Could not stage the retained archive. Check its mount, permissions and VM free space."
                        if saved["operation"] == "upload" and not saved.get("job"):
                            try:
                                with publishing.store.transaction() as db:
                                    artifact = publishing.store.get(db, "artifacts", saved["artifact"])
                                if archive_backed(artifact):
                                    workdir = root / "archive-work" / service
                                    if artifact.get("depot_archives"):
                                        payload = workspace.enter_context(unpack_depots(artifact, workdir))
                                    elif storage := artifact.get("archive_storage"):
                                        payload = workspace.enter_context(unpack_retained_release(storage, artifact["source"], workdir))
                                    else:
                                        payload = workspace.enter_context(unpack_archive(artifact["source"], workdir))
                                    if digest(scan(payload)) != artifact["digest"]:
                                        raise ReleaseImportError("The unpacked archive does not match the prepared build.")
                                else:
                                    publishing.verify_snapshot(artifact)
                                snapshot_ok = True
                            except RetainedArchiveError as exc:
                                source_failure = str(exc)
                                needs_restore = True
                            except ReleaseImportError as exc:
                                source_failure = str(exc)
                            except (OSError, RuntimeError, ValueError):
                                pass
                        with publishing.store.transaction() as db:
                            run = publishing.store.get(db, "runs", saved["id"])
                            if run["state"] != "queued":
                                continue
                            if run.get("job"):
                                publishing._cancel_queued(db, run)
                                progress = True
                                continue
                            failure = "Check authentication, tool installation, configuration and artifact reviews"
                            try:
                                if run["operation"] == "promote-beta":
                                    from lib.publishing_steam import beta_branch

                                    beta_branch(publishing.store.get(db, "releases", run["release"])["branch"])
                                    command = []
                                else:
                                    if publishing.has_unresolved_upload(db, run["project_config"]):
                                        failure = "Reconcile the destination's earlier upload, then approve this build again"
                                        raise ValueError(failure)
                                    artifact = publishing.store.get(db, "artifacts", run["artifact"])
                                    if not snapshot_ok:
                                        if archive_backed(artifact):
                                            failure = source_failure
                                            if needs_restore:
                                                artifact["archive_needs_restore"] = True
                                                publishing.store.put(db, "artifacts", artifact)
                                        else:
                                            artifact["invalid_snapshot"] = True
                                            publishing.store.put(db, "artifacts", artifact)
                                            failure = "Retained build is unavailable or changed; prepare it again"
                                        raise ValueError(failure)
                                    publishing._valid_artifact(db, artifact)
                                    if payload is not None:
                                        if artifact.pop("archive_needs_restore", None):
                                            publishing.store.put(db, "artifacts", artifact)
                                        artifact["snapshot"] = str(payload)
                                    command = upload_command(publishing, run, artifact)
                            except (OSError, RuntimeError, ValueError):
                                run.update(state="preflight-failed", message=failure, finished=now())
                                publishing.store.put(db, "runs", run)
                                if run.get("release"):
                                    release = publishing.store.get(db, "releases", run["release"])
                                    release["state"] = "preflight-failed"
                                    publishing.store.put(db, "releases", release)
                                db.execute("DELETE FROM dispatches WHERE identity=?", (run["identity"],))
                                progress = True
                                continue
                            run.update(state="running", started=now())
                            publishing.store.put(db, "runs", run)
                        try:
                            if run["operation"] == "promote-beta":
                                from lib.publishing_steam import execute_beta

                                outcome = execute_beta(publishing, run)
                            else:
                                outcome = execute(publishing, run, command, lease_fd=lease_fd)
                        except Exception:
                            outcome = {"state": "unknown", "message": "Worker interrupted; inspect provider state before retrying", "finished": now()}
                        with publishing.store.transaction() as db:
                            run = publishing.store.get(db, "runs", run["id"])
                            run.update(outcome)
                            follow_uploaded_build(run)
                            publishing.store.put(db, "runs", run)
                            if run.get("release") and outcome["state"] == "unknown":
                                release = publishing.store.get(db, "releases", run["release"])
                                release["state"] = "unknown"
                                publishing.store.put(db, "releases", release)
                            for job in publishing.store.records(db, "jobs"):
                                if not outcome.get("needs_login") or job.get("source") == "github":
                                    continue
                                project = publishing.store.get(db, "projects", job["project"])
                                if project["provider"] == run["project_config"]["provider"]:
                                    publishing._stop_job(db, job, "paused")
                        progress = True
                except RuntimeError:
                    continue
            if not progress:
                return


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--home")
    parser.add_argument("--queue", choices=("dispatch", "preparation", "all"), default="all")
    args = parser.parse_args()
    try:
        work(Publishing(args.home), queue=args.queue)
        return 0
    except (OSError, RuntimeError, ValueError):
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

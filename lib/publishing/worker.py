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
import stat
import subprocess
import time

from lib.atomic_io import write_text_atomic
from lib.publishing.workflow import PROVIDERS, Publishing, steam_depots
from lib.publishing.archive import archive_backed, clear_workspace, stage_archive
from lib.publishing.auth import credential_paths, environment, executable
from lib.publishing.github import ReleaseImportError
from lib.publishing.itch import assigned_build_id, follow_uploaded_build
from lib.publishing.preparation import allow_separate_preparation_worker, work_preparations
from lib.publishing.release_storage import RetainedArchiveError
from lib.publishing.store import PublishingBusy, file_lock, now, private_directory
from lib.publishing.switches import switch_waiting
from lib.release_management import validate_release_tag


_STEAM_BUILD_RESULT = re.compile(
    r"[ \t]*(?:\[[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2}\]: )?"
    r"Successfully finished AppID ([0-9]{1,10}) build (?:preview|\(BuildID ([1-9][0-9]{0,9})\))\.?[ \t]*",
    re.IGNORECASE,
)


class ButlerSignInRequired(RuntimeError):
    """The upload cannot start without a saved Butler session."""


def steam_build_result(line: str) -> tuple[str, str] | None:
    match = _STEAM_BUILD_RESULT.fullmatch(line.rstrip("\r\n"))
    if match and (match[2] is None or int(match[2]) <= 4294967295):
        return match[1], match[2] or ""
    return None


def read_steam_build_log(script: Path) -> str:
    # SteamCMD can omit lines from the console. Each invocation has a fresh
    # private output directory, including when the source is on a share.
    path = script.parent / "output" / script.with_suffix(".log").name
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode):
                return ""
            offset = max(0, info.st_size - 65536)
            stream.seek(offset)
            data = stream.read(65536)
            return (data.partition(b"\n")[2] if offset else data).decode("utf-8", errors="replace")
    except OSError:
        return ""


def upload_command(publishing: Publishing, run: dict, artifact: dict) -> list[str]:
    project = run["project_config"]
    service = project["provider"]
    binary = executable(service, publishing.home)
    native = credential_paths(service, publishing.home)
    if service == "butler":
        if not native.is_file():
            raise ButlerSignInRequired("Sign in to itch.io before uploading")
        command = [binary, "-i", str(native), "--json", "push", artifact["snapshot"], project["target"],
                   "--userversion", artifact["build_id"]]
        if project.get("hidden"):
            command.append("--hidden")
        return command
    workspace = (Path(artifact["snapshot"]).parent if archive_backed(artifact)
                 else publishing.store.root / "archive-work" / "steamcmd")
    private_directory(workspace)
    directory = private_directory(workspace / "steam")
    label = run["id"]
    try:
        version = validate_release_tag(artifact.get("build_id"))
    except ValueError:
        pass  # Keep the run ID when an older build has no usable version.
    else:
        label = f"{version} ({label})"
    return steam_build_command(project, artifact["snapshot"], directory, label, binary)


def steam_build_command(project: dict, payload: str, directory: Path, label: str, binary: str, *, preview: bool = False) -> list[str]:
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
        content = str(Path(payload) / depot_id) if grouped else payload
        write_text_atomic(str(depot), '"DepotBuild" { "DepotID" ' + quote(depot_id) +
                          ' "ContentRoot" ' + quote(content) +
                          ' "FileMapping" { "LocalPath" "*" "DepotPath" "." "Recursive" "1" } }\n', mode=0o600)
        mappings.append(quote(depot_id) + " " + quote(str(depot)))
    app = directory / f'app_build_{project["target"]}.vdf'
    write_text_atomic(str(app), '"AppBuild" { "AppID" ' + quote(project["target"]) + ' "Desc" ' + quote(label) +
                      (' "Preview" "1"' if preview else '') + ' "BuildOutput" ' + quote(str(output)) + ' "ContentRoot" ' + quote(payload) +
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
        results = (steam_build_result(line) for line in output.splitlines())
        builds = {result[1] for result in results if result and result[1] and (not destination or result[0] == destination)}
        if len(builds) == 1:
            return builds.pop()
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
    try:
        child = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                 env=environment(publishing.home), cwd=str(publishing.home), umask=0o077, start_new_session=True,
                                 pass_fds=() if lease_fd is None else (lease_fd,))
    except OSError:
        return {"state": "preflight-failed", "finished": now(),
                "message": "The upload tool could not start. Check its installation and upload this build again."}
    with child as process:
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
    receipt_text = text
    if completed and service == "steamcmd" and command[-3:-2] == ["+run_app_build"]:
        if received > len(output):
            receipt_text = receipt_text.partition("\n")[2]
        receipt_text += "\n" + read_steam_build_log(Path(command[-2]))
    reported = receipt(receipt_text, service, destination=destination) if completed or assignment else ""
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
    if queue in {"discovery", "all"}:
        from lib.publishing.discovery import discover

        discover(publishing)
    if queue in {"runners", "all"}:
        from lib.publishing.runners import dispatch_waiting

        dispatch_waiting(publishing)


def _recover_running(publishing: Publishing, root: Path) -> set[str]:
    # The supervisor can die before its native uploader. Keep the run active
    # until the inherited provider lease proves that native I/O has stopped.
    with publishing.store.transaction() as db:
        runs = [json.loads(row[0]) for row in db.execute(
            "SELECT document FROM records WHERE kind='runs' AND json_extract(document,'$.state')='running'")]
    busy = set()
    for run in runs:
        service = run["project_config"]["provider"]
        lease = ExitStack()
        try:
            lease.enter_context(file_lock(root / (service + ".lock")))
        except (PublishingBusy, OSError, ValueError):
            # We also cannot prove the native tool exited if its lease is unreadable.
            busy.add(service)
            continue
        with lease, publishing.store.transaction() as db:
            run = publishing.store.get(db, "runs", run["id"])
            if run["state"] != "running":
                continue
            run.update(state="unknown", message="Supervisor interrupted; reconcile before retrying", finished=now())
            if run.get("release"):
                release = publishing.store.get(db, "releases", run["release"])
                # Older workers could save the release before its run.
                if (release["state"] == "verified"
                        and release.get("live_check", {}).get("build_id") == release["build_id"]):
                    run.update(state="promoted", receipt=release["build_id"], finished=release["finished"],
                               message="Live beta BuildID was verified by the previous worker")
                elif release["state"] == "preflight-failed":
                    run.update(state="preflight-failed", finished=release["finished"],
                               message="The previous worker stopped the promotion before dispatch")
                elif release["state"] != "unknown":
                    release["state"] = "unknown"
                    publishing.store.put(db, "releases", release)
            publishing.store.put(db, "runs", run)
    return busy


def _dispatch(publishing: Publishing) -> None:
    root = private_directory(publishing.store.root)
    with file_lock(root / "worker.lock"):
        allow_separate_preparation_worker(publishing)
        recovering = _recover_running(publishing, root)
        # A native child inherits the provider lease. Reclaim staging left by
        # an interrupted supervisor only after that child has released it.
        for service in PROVIDERS:
            if service in recovering:
                continue
            try:
                with file_lock(root / (service + ".lock")):
                    clear_workspace(root / "archive-work" / service)
            except (OSError, RuntimeError, ValueError):
                continue
        while True:
            # Each pass follows the uploads that just finished.
            switch_waiting(publishing)
            with publishing.store.transaction() as db:
                queued = [run for run in publishing.store.records(db, "runs") if run["state"] == "queued"]
            if not queued:
                return
            progress = False
            for saved in reversed(queued):
                service = saved["project_config"]["provider"]
                if service in recovering:
                    continue
                lock = ExitStack()
                try:
                    lease_fd = lock.enter_context(file_lock(root / (service + ".lock")))
                except PublishingBusy:
                    continue
                except (OSError, ValueError):
                    with publishing.store.transaction() as db:
                        run = publishing.store.get(db, "runs", saved["id"])
                        if run["state"] == "queued":
                            _fail_preflight(publishing, db, run, "Could not use the storefront lock. Check the publishing VM's private state directory and permissions.")
                            progress = True
                    continue
                try:
                    with lock, ExitStack() as workspace:
                        snapshot_ok = False
                        needs_restore = False
                        steam_workdir_ok = True
                        payload = None
                        source_failure = "Could not stage the retained archive. Check its mount, permissions and VM free space."
                        if saved["operation"] == "upload" and not saved.get("job"):
                            try:
                                with publishing.store.transaction() as db:
                                    artifact = publishing.store.get(db, "artifacts", saved["artifact"])
                                workdir = root / "archive-work" / service
                                if archive_backed(artifact):
                                    payload = workspace.enter_context(stage_archive(artifact, workdir))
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
                            if snapshot_ok and service == "steamcmd" and payload is None:
                                try:
                                    clear_workspace(workdir)
                                    workspace.callback(clear_workspace, workdir)
                                except (OSError, ValueError):
                                    steam_workdir_ok = False
                        with publishing.store.transaction() as db:
                            run = publishing.store.get(db, "runs", saved["id"])
                            if run["state"] != "queued":
                                continue
                            if run.get("job"):
                                publishing._cancel_queued(db, run)
                                progress = True
                                continue
                            failure = "Check authentication, tool installation and configuration"
                            try:
                                if run["operation"] == "promote-beta":
                                    from lib.publishing.steam import beta_branch

                                    beta_branch(publishing.store.get(db, "releases", run["release"])["branch"])
                                    command = []
                                else:
                                    if publishing.has_unresolved_upload(db, run["project_config"]):
                                        failure = "Reconcile the destination's earlier upload, then upload this build again"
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
                                    if not steam_workdir_ok:
                                        failure = "Could not clear temporary SteamPipe files. Check the VM storage and permissions."
                                        raise ValueError(failure)
                                    command = upload_command(publishing, run, artifact)
                            except ButlerSignInRequired as exc:
                                _fail_preflight(publishing, db, run, str(exc), needs_login=True)
                                progress = True
                                continue
                            except (OSError, RuntimeError, ValueError):
                                _fail_preflight(publishing, db, run, failure)
                                progress = True
                                continue
                            run.update(state="running", started=now())
                            publishing.store.put(db, "runs", run)
                        try:
                            if run["operation"] == "promote-beta":
                                from lib.publishing.steam import execute_beta

                                outcome = execute_beta(publishing, run)
                            else:
                                outcome = execute(publishing, run, command, lease_fd=lease_fd)
                        except Exception:
                            outcome = {"state": "unknown", "message": "Worker interrupted; inspect provider state before retrying", "finished": now()}
                        with publishing.store.transaction() as db:
                            run = publishing.store.get(db, "runs", run["id"])
                            if run.get("release"):
                                release = publishing.store.get(db, "releases", run["release"])
                                release.update(state={"promoted": "verified", "unknown": "unknown",
                                                      "preflight-failed": "preflight-failed"}[outcome["state"]],
                                               finished=outcome["finished"])
                                if "live_check" in outcome:
                                    release["live_check"] = outcome.pop("live_check")
                                publishing.store.put(db, "releases", release)
                            run.update(outcome)
                            follow_uploaded_build(run)
                            publishing.store.put(db, "runs", run)
                            if outcome["state"] == "preflight-failed" and run["operation"] == "upload":
                                db.execute("DELETE FROM dispatches WHERE identity=? AND run=?", (run["identity"], run["id"]))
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


def _fail_preflight(publishing: Publishing, db, run: dict, message: str, *, needs_login: bool = False) -> None:
    run.update(state="preflight-failed", message=message, finished=now())
    if needs_login:
        run["needs_login"] = True
    publishing.store.put(db, "runs", run)
    if run.get("release"):
        release = publishing.store.get(db, "releases", run["release"])
        release.update(state="preflight-failed", finished=run["finished"])
        publishing.store.put(db, "releases", release)
    db.execute("DELETE FROM dispatches WHERE identity=? AND run=?", (run["identity"], run["id"]))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--home")
    parser.add_argument("--queue", choices=("dispatch", "preparation", "discovery", "runners", "all"), default="all")
    args = parser.parse_args()
    try:
        work(Publishing(args.home), queue=args.queue)
        return 0
    except (OSError, RuntimeError, ValueError):
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

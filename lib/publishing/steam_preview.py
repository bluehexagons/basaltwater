"""Validate a prepared Steam build with SteamPipe's manifest-only mode."""

from __future__ import annotations

from contextlib import ExitStack
import json
from pathlib import Path
import shutil

from lib.publishing.workflow import Publishing, project_revision
from lib.publishing.archive import archive_backed, clear_workspace, stage_archive
from lib.publishing.auth import credential_paths, environment, executable
from lib.publishing.release_storage import RetainedArchiveError
from lib.publishing.store import PublishingBusy, file_lock, now, private_directory
from lib.streamed_process import run_streamed


def _preview_project(publishing: Publishing, db, artifact: dict) -> dict:
    project = publishing.store.get(db, "projects", artifact["project"])
    if (project["provider"] != "steamcmd" or artifact["project_revision"] != project_revision(project)
            or artifact.get("invalid_snapshot") or artifact.get("archive_needs_restore")):
        raise ValueError("Prepare a current Steam build before running a SteamPipe preview.")
    return project


def queue_steam_preview(publishing: Publishing, artifact_id: str) -> None:
    with publishing.store.transaction() as db:
        artifact = publishing.store.get(db, "artifacts", artifact_id)
        _preview_project(publishing, db, artifact)
        if artifact.get("steam_preview", {}).get("state") not in {"queued", "running"}:
            artifact["steam_preview"] = {"state": "queued", "requested": now()}
            publishing.store.put(db, "artifacts", artifact)


def _run_steam_preview(publishing: Publishing, project: dict, artifact: dict, lease: int) -> bool:
    from lib.publishing.worker import read_steam_build_log, steam_build_command, steam_build_result

    directory = publishing.store.root / "archive-work" / "steam-preview"
    clear_workspace(directory)
    private_directory(directory)
    try:
        with ExitStack() as workspace:
            if archive_backed(artifact):
                payload = workspace.enter_context(stage_archive(artifact, directory / "content"))
            else:
                publishing.verify_snapshot(artifact)
                payload = Path(artifact["snapshot"])
            credential_paths("steamcmd", publishing.home)
            command = steam_build_command(project, str(payload), directory, "Basaltwater preview " + artifact["id"],
                                          executable("steamcmd", publishing.home), preview=True)
            completed = False
            upload_receipt = False

            def receive(line: str) -> None:
                nonlocal completed, upload_receipt
                result = steam_build_result(line)
                if result is not None:
                    completed = completed or result == (project["target"], "")
                    upload_receipt = upload_receipt or bool(result[1])

            code = run_streamed(command, timeout=900, on_output=receive, cwd=str(publishing.home),
                                env=environment(publishing.home), pass_fds=(lease,))
            for line in read_steam_build_log(Path(command[4])).splitlines():
                receive(line)
            return code == 0 and completed and not upload_receipt
    finally:
        shutil.rmtree(directory)


def work_steam_preview(publishing: Publishing) -> bool:
    with publishing.store.transaction() as db:
        row = db.execute("""SELECT document FROM records WHERE kind='artifacts'
            AND json_extract(document,'$.steam_preview.state') IN ('queued','running')
            ORDER BY json_extract(document,'$.steam_preview.requested') LIMIT 1""").fetchone()
    if row is None:
        return False
    artifact = json.loads(row[0])
    with ExitStack() as locks:
        needs_restore = False
        try:
            lease = locks.enter_context(file_lock(publishing.store.root / "steamcmd.lock"))
            with publishing.store.transaction() as db:
                artifact = publishing.store.get(db, "artifacts", artifact["id"])
                project = _preview_project(publishing, db, artifact)
                artifact["steam_preview"]["state"] = "running"
                publishing.store.put(db, "artifacts", artifact)
            verified = _run_steam_preview(publishing, project, artifact, lease)
        except PublishingBusy:
            # A native Steam command can hold the lease. The next tick retries.
            return False
        except RetainedArchiveError:
            verified = False
            needs_restore = True
        except (OSError, RuntimeError, ValueError):
            verified = False
        with publishing.store.transaction() as db:
            current = publishing.store.get(db, "artifacts", artifact["id"])
            current["steam_preview"].update(state="verified" if verified else "failed", finished=now())
            if needs_restore:
                current["archive_needs_restore"] = True
            publishing.store.put(db, "artifacts", current)
    return True

"""Durable panel requests for read-only build intake."""

from __future__ import annotations

import http.client
import os
from pathlib import Path
import shutil
import zipfile

from lib.publishing import Publishing, project_revision
from lib.publishing_archive import clear_workspace, unpack_retained_release, unwrap_release
from lib.publishing_artifacts import scan
from lib.publishing_github import ReleaseImportError, ReleasePending, download_release, extract_release_archive, release_asset_name, resolve_release
from lib.publishing_itch import work_check
from lib.publishing_release_storage import clean_release_archives, queue_archive_cleanup, release_storage, retained_name
from lib.publishing_store import digest, file_lock, identifier, now, private_directory
from lib.release_management import validate_release_tag


def queue_preparation(publishing: Publishing, project_id: str, *, tag: str = "", asset: str = "",
                      latest: bool = False) -> dict:
    with publishing.store.transaction() as db:
        project = publishing.store.get(db, "projects", project_id)
        revision = project_revision(project)
        source = {"kind": "directory"}
        if latest or tag or asset:
            if not project.get("github_repository"):
                raise ValueError("Configure a GitHub repository first")
            if latest and (tag or asset):
                raise ValueError("Use the saved archive filename for the latest release, or specify a release tag")
            if not latest and not tag:
                raise ValueError("Specify the release tag or select the latest release")
            name = asset or project.get("github_asset")
            if not name:
                raise ValueError("Select an archive or save its name in the destination")
            source = {"kind": "github", "repository": project["github_repository"],
                      "tag": "" if latest else validate_release_tag(tag), "asset": release_asset_name(name)}
            if not asset and project.get("github_asset"):
                source["pattern"] = True
            if latest and project.get("github_prerelease"):
                source["prerelease"] = True
        elif project.get("archive_root"):
            source = {"kind": "archive"}
        elif not (project.get("build_root") or project["repository"]):
            raise ValueError("Configure a completed export or shared ZIP directory first")
        for pending in publishing.store.records(db, "preparations"):
            if pending["project"] == project_id and pending["state"] in {"queued", "running"}:
                if pending["project_revision"] == revision and pending["source"] == source:
                    return pending
                raise ValueError("Wait for this project's current preparation")
        record = {"id": publishing.store.new_id(), "project": project_id, "project_revision": revision,
                  "source": source, "state": "queued", "created": now()}
        return publishing.store.put(db, "preparations", record)


def _paths(publishing: Publishing, request: dict) -> tuple[Path, Path]:
    name = identifier(request["id"])
    return publishing.store.root / "imports" / name, publishing.store.root / "artifacts" / name


def queue_github_check(publishing: Publishing, db, job: dict) -> bool:
    if db.execute("""SELECT 1 FROM records WHERE kind='preparations'
        AND json_extract(document,'$.project')=? AND json_extract(document,'$.state') IN ('queued','running') LIMIT 1""",
                  (job["project"],)).fetchone():
        return False
    project = publishing.store.get(db, "projects", job["project"])
    source = {"kind": "github", "repository": project.get("github_repository", ""), "tag": "",
              "asset": project.get("github_asset", ""), "pattern": True, "prerelease": bool(project.get("github_prerelease"))}
    record = {"id": publishing.store.new_id(), "project": job["project"], "project_revision": job["project_revision"],
              "source": source, "state": "queued", "created": now(), "job": job["id"], "job_revision": job.get("revision", 0)}
    publishing.store.put(db, "preparations", record)
    return True


def _current_job(publishing: Publishing, db, request: dict) -> dict | None:
    job = publishing.store.get(db, "jobs", request["job"])
    if job["state"] == "enabled" and job.get("revision", 0) == request["job_revision"]:
        return job
    return None


def _finish(publishing: Publishing, db, request: dict, *, unchanged: bool = False, waiting: bool = False) -> None:
    storage = request.pop("archive_storage", None)
    if storage and request.get("artifact") != storage["id"]:
        exists = db.execute("SELECT 1 FROM records WHERE kind='artifacts' AND id=?", (storage["id"],)).fetchone()
        if exists:
            request.update(state="prepared", artifact=storage["id"], message="Ready for build review.")
        else:
            queue_archive_cleanup(publishing.store, db, storage)
    if "job" in request:
        job = _current_job(publishing, db, request)
        if job is None:
            db.execute("DELETE FROM records WHERE kind='preparations' AND id=?", (request["id"],))
            return
        job["last_checked"] = now()
        if request["state"] == "prepared" or unchanged:
            job["last_source"] = request["source"]
            job["failures"] = 0
            job.pop("last_error", None)
        else:
            job["failures"] = 0 if waiting else job["failures"] + 1
            job["last_error"] = request["message"]
            if job["failures"] >= 3:
                publishing._stop_job(db, job, "paused")
        publishing.store.put(db, "jobs", job)
        if unchanged or waiting:
            db.execute("DELETE FROM records WHERE kind='preparations' AND id=?", (request["id"],))
            return
    request["finished"] = now()
    publishing.store.put(db, "preparations", request)


def recover_preparations(publishing: Publishing) -> None:
    """Called under the worker lease before claiming queued operations."""
    root = publishing.store.root
    try:
        with file_lock(root / "archive-preparation.lock"):
            clear_workspace(root / "archive-work" / "preparation")
        clear_workspace(root / "archive-work" / "github")
    except (OSError, RuntimeError, ValueError):
        # An active preparation may belong to the scheduler or the CLI.
        # Workspace errors are reported when its next archive is prepared.
        pass
    with publishing.store.transaction() as db:
        running = [request for request in publishing.store.records(db, "preparations") if request["state"] == "running"]
    for request in running:
        staging, destination = _paths(publishing, request)
        if staging.exists():
            shutil.rmtree(staging)
        with publishing.store.transaction() as db:
            exists = db.execute("SELECT 1 FROM records WHERE kind='artifacts' AND id=?", (request["id"],)).fetchone()
            if exists and request["source"]["kind"] == "github":
                request["source"] = publishing.store.get(db, "artifacts", request["id"])["source"]
        if exists:
            request.update(state="prepared", artifact=request["id"], message="Ready for build review.")
        else:
            if destination.exists():
                shutil.rmtree(destination)
            request.update(state="failed", message="Preparation was interrupted. Prepare the build again.")
        with publishing.store.transaction() as db:
            _finish(publishing, db, request)


def allow_separate_preparation_worker(publishing: Publishing) -> None:
    """Call while holding worker.lock to exclude pre-upgrade shared workers."""
    with publishing.store.transaction() as db:
        publishing.store.put(db, "settings", {"id": "separate-preparation-worker"})


def work_preparations(publishing: Publishing) -> None:
    root = private_directory(publishing.store.root)
    with publishing.store.transaction() as db:
        separated = db.execute("SELECT 1 FROM records WHERE kind='settings' AND id='separate-preparation-worker'").fetchone()
    if not separated:
        # An older dispatcher may have been detached before the upgrade. Give
        # it time to finish before recovering or claiming its preparation queue.
        with file_lock(root / "worker.lock"):
            allow_separate_preparation_worker(publishing)
    with file_lock(root / "preparation-worker.lock"):
        recover_preparations(publishing)
        while work_check(publishing) or work_preparation(publishing):
            pass
        clean_release_archives(publishing.store)


def _import_github(publishing: Publishing, project: dict, request: dict, job: dict | None = None) -> dict | None:
    source = request["source"]
    metadata, token = resolve_release(publishing.home, source["repository"], source["tag"], source["asset"],
                                      private=project.get("github_private", False), prerelease=source.get("prerelease", False),
                                      pattern=source.get("pattern", False))
    request["source"] = metadata
    artifact = {"id": request["id"], "project": project["id"], "project_revision": request["project_revision"],
                "source": metadata, "build_id": metadata["tag"], "created": now()}
    with publishing.store.transaction() as db:
        if job and _current_job(publishing, db, request) is None:
            return None
        if job and job.get("last_source") == metadata:
            return None
        if existing := publishing._matching_prepared(db, artifact):
            return existing
    if mount := project.get("github_storage"):
        storage = {"mount": mount, "id": request["id"]}
        if project.get("github_unwrap"):
            storage["unwrap"] = True
        request["archive_storage"] = storage
        with publishing.store.transaction() as db:
            publishing.store.put(db, "preparations", {**request, "source": source})
        return _retain_github(publishing, project, artifact, job, storage, token)

    staging, destination = _paths(publishing, request)
    private_directory(staging.parent)
    staging.mkdir(mode=0o700)
    try:
        archive = staging / "release.archive"
        download_release(metadata, token, archive)
        private_directory(destination.parent)
        destination.mkdir(mode=0o700)
        try:
            extract_release_archive(archive, destination, metadata["asset"])
            if project.get("github_unwrap"):
                unwrap_release(destination)
            entries = scan(destination)
        except BaseException:
            shutil.rmtree(destination)
            raise
        artifact.update(snapshot=str(destination), entries=entries, digest=digest(entries))
        return publishing._save_prepared(project, artifact, job=job, payload=destination)
    finally:
        shutil.rmtree(staging)


def _retain_github(publishing: Publishing, project: dict, artifact: dict, job: dict | None, storage: dict, token: str) -> dict:
    metadata = artifact["source"]
    with release_storage(storage["mount"], create=True) as (root, fd):
        temporary = root / retained_name(storage["id"], partial=True)
        download_release(metadata, token, temporary)
        temporary.rename(root / retained_name(storage["id"]))
        os.fsync(fd)
    with unpack_retained_release(storage, metadata, publishing.store.root / "archive-work/github") as payload:
        entries = scan(payload)
        artifact.update(archive_storage=storage, entries=entries, digest=digest(entries))
        return publishing._save_prepared(project, artifact, job=job, payload=payload)


def work_preparation(publishing: Publishing) -> bool:
    with publishing.store.transaction() as db:
        pending = [request for request in publishing.store.records(db, "preparations") if request["state"] == "queued"]
        if not pending:
            return False
        request = pending[-1]
        request.update(state="running", started=now())
        publishing.store.put(db, "preparations", request)
    unchanged = waiting = False
    try:
        with publishing.store.transaction() as db:
            project = publishing.store.get(db, "projects", request["project"])
            job = _current_job(publishing, db, request) if "job" in request else None
            if "job" in request and job is None:
                _finish(publishing, db, request)
                return True
        if request["project_revision"] != project_revision(project):
            message = ("Project configuration changed. Resume the schedule to accept the current settings." if job
                       else "Project configuration changed. Request preparation again.")
            raise ReleaseImportError(message)
        if request["source"]["kind"] == "github":
            artifact = _import_github(publishing, project, request, job)
        else:
            artifact = publishing.prepare(request["project"], request=request)
        unchanged = artifact is None
        if artifact is not None:
            request.update(state="prepared", artifact=artifact["id"], message="Ready for build review.")
    except ReleasePending as exc:
        waiting = True
        request.update(state="failed", message=str(exc))
    except ReleaseImportError as exc:
        request.update(state="failed", message=str(exc))
    except (OSError, ValueError, RuntimeError, http.client.HTTPException, zipfile.BadZipFile, NotImplementedError):
        request.update(state="failed", message="Could not prepare the build. Check the completed export or archive contents, file permissions and free space.")
    with publishing.store.transaction() as db:
        _finish(publishing, db, request, unchanged=unchanged, waiting=waiting)
    return True

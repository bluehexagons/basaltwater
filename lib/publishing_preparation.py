"""Durable panel requests for read-only build intake."""

from __future__ import annotations

import http.client
from pathlib import Path
import shutil
import zipfile

from lib.publishing import Publishing, project_revision
from lib.publishing_archive import clear_workspace
from lib.publishing_artifacts import scan
from lib.publishing_github import ReleaseImportError, asset_name, download_release, extract_zip
from lib.publishing_itch import work_check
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
                raise ValueError("Use the saved ZIP asset for the latest release, or specify a release tag")
            if not latest and not tag:
                raise ValueError("Specify the release tag or select the latest release")
            name = asset or project.get("github_asset")
            if not name:
                raise ValueError("Select a ZIP asset or save its name in the destination")
            source = {"kind": "github", "repository": project["github_repository"],
                      "tag": "" if latest else validate_release_tag(tag), "asset": asset_name(name)}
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


def recover_preparations(publishing: Publishing) -> None:
    """Called under the worker lease before claiming queued operations."""
    root = publishing.store.root
    try:
        with file_lock(root / "archive-preparation.lock"):
            clear_workspace(root / "archive-work" / "preparation")
    except (OSError, RuntimeError, ValueError):
        # An active preparation may belong to the scheduler or the CLI.
        # Workspace errors are reported when its next archive is prepared.
        pass
    with publishing.store.transaction() as db:
        for request in publishing.store.records(db, "preparations"):
            if request["state"] != "running":
                continue
            staging, destination = _paths(publishing, request)
            if staging.exists():
                shutil.rmtree(staging)
            if db.execute("SELECT 1 FROM records WHERE kind='artifacts' AND id=?", (request["id"],)).fetchone():
                request.update(state="prepared", artifact=request["id"], message="Ready for build review.")
                if request["source"]["kind"] == "github":
                    request["source"] = publishing.store.get(db, "artifacts", request["id"])["source"]
            else:
                if destination.exists():
                    shutil.rmtree(destination)
                request.update(state="failed", message="Preparation was interrupted. Prepare the build again.")
            request["finished"] = now()
            publishing.store.put(db, "preparations", request)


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


def _import_github(publishing: Publishing, project: dict, request: dict) -> dict:
    staging, destination = _paths(publishing, request)
    private_directory(staging.parent)
    staging.mkdir(mode=0o700)
    try:
        source = request["source"]
        archive = staging / "release.zip"
        metadata = download_release(publishing.home, source["repository"], source["tag"], source["asset"], archive,
                                    private=project.get("github_private", False))
        private_directory(destination.parent)
        destination.mkdir(mode=0o700)
        try:
            extract_zip(archive, destination)
            entries = scan(destination)
        except BaseException:
            shutil.rmtree(destination)
            raise
        artifact = {"id": request["id"], "project": project["id"], "project_revision": request["project_revision"],
                    "source": metadata, "build_id": metadata["tag"], "snapshot": str(destination),
                    "entries": entries, "digest": digest(entries), "created": now()}
        return publishing._save_prepared(project, artifact)
    finally:
        shutil.rmtree(staging)


def work_preparation(publishing: Publishing) -> bool:
    with publishing.store.transaction() as db:
        pending = [request for request in publishing.store.records(db, "preparations") if request["state"] == "queued"]
        if not pending:
            return False
        request = pending[-1]
        request.update(state="running", started=now())
        publishing.store.put(db, "preparations", request)
    try:
        with publishing.store.transaction() as db:
            project = publishing.store.get(db, "projects", request["project"])
        if request["project_revision"] != project_revision(project):
            raise ReleaseImportError("Project configuration changed. Request preparation again.")
        if request["source"]["kind"] == "github":
            artifact = _import_github(publishing, project, request)
        else:
            artifact = publishing.prepare(request["project"], request=request)
        request.update(state="prepared", artifact=artifact["id"], message="Ready for build review.")
        if request["source"]["kind"] == "github":
            request["source"] = artifact["source"]
    except ReleaseImportError as exc:
        request.update(state="failed", message=str(exc))
    except (OSError, ValueError, RuntimeError, http.client.HTTPException, zipfile.BadZipFile, NotImplementedError):
        request.update(state="failed", message="Could not prepare the build. Check the completed export or ZIP contents, file permissions and free space.")
    with publishing.store.transaction() as db:
        request["finished"] = now()
        publishing.store.put(db, "preparations", request)
    return True

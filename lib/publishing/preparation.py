"""Durable panel requests for read-only build intake."""

from __future__ import annotations

from contextlib import ExitStack, nullcontext
import http.client
import json
import os
from pathlib import Path
import re
import shutil
import zipfile

from lib.publishing.workflow import Publishing, project_revision, steam_depots
from lib.publishing.archive import clear_workspace, retained_archives, unpack_retained_release, unwrap_release
from lib.publishing.artifacts import MAX_BYTES, MAX_FILES, scan
from lib.publishing.github import (
    ArchiveSelectionChanged, GitHubRetry, ReleaseImportError, ReleasePending, _release_request, download_release,
    expand_asset_pattern, extract_release_archive, redownload_release, release_asset_name, release_asset_pattern, resolve_depot_archives,
    resolve_release, suggest_asset_pattern,
)
from lib.publishing.itch import work_check, work_preview
from lib.publishing.provenance import release_provenance, verify_archive
from lib.publishing.release_storage import (
    ArchiveMountPending, clean_release_archives, queue_archive_cleanup, release_storage, retained_name,
)
from lib.publishing.store import digest, file_lock, identifier, now, private_directory
from lib.release_management import validate_release_tag


class ReleaseTrackChanged(ValueError):
    """A single-channel release choice no longer matches the track."""


def require_single_itch_track(store, db, track_id: str, project: dict) -> dict:
    try:
        track = store.get(db, "publishing_tracks", track_id)
    except ValueError:
        track = {}
    if track.get("destinations") != [project["id"]] or project["provider"] != "butler":
        raise ReleaseTrackChanged("This release track changed. Open the project to choose a new release.")
    return track


def _mapped_depot_source(project: dict, tag: str = "") -> dict:
    return {"kind": "github-depots", "repository": project["github_repository"], "tag": tag,
            "depots": {depot: {"asset": filename} for depot, filename in project["github_depot_assets"].items()},
            "pattern": True, "prerelease": not tag and bool(project.get("github_prerelease"))}


def queue_preparation(publishing: Publishing, project_id: str, *, tag: str = "", asset: str = "",
                      latest: bool = False, archive_pin: str = "", expected_revision: str = "",
                      depots: dict[str, str] | None = None, remember: str = "", single_itch_track: str = "") -> dict:
    with publishing.store.transaction() as db:
        project = publishing.store.get(db, "projects", project_id)
        if single_itch_track:
            require_single_itch_track(publishing.store, db, single_itch_track, project)
            if not archive_pin:
                raise ValueError("Select a GitHub release archive again")
        revision = project_revision(project)
        if archive_pin and (not tag or not asset or latest or not re.fullmatch(r"[0-9a-f]{64}", archive_pin)
                            or not expected_revision):
            raise ValueError("Select a GitHub release archive again")
        if expected_revision and expected_revision != revision:
            raise ValueError("Destination changed; browse releases again")
        if remember and (remember not in {"exact", "versioned"} or not (archive_pin or depots)):
            raise ValueError("Select exact GitHub release archives to remember their filenames")
        source = {"kind": "directory"}
        if (depots is None and project.get("github_depot_assets") and (latest or tag)
                and not (asset or archive_pin or latest and tag)):
            source = _mapped_depot_source(project, validate_release_tag(tag) if tag else "")
        elif project.get("extra_depots") or depots is not None:
            if (not project.get("extra_depots") or not depots or set(depots) != set(steam_depots(project))
                    or not expected_revision or not tag or asset or latest or archive_pin):
                raise ValueError("Choose an archive for every Steam depot from one GitHub release.")
            choices = {}
            for depot in sorted(depots, key=int):
                pin, separator, name = depots[depot].partition("|")
                if not separator or not re.fullmatch(r"[0-9a-f]{64}", pin):
                    raise ValueError("Choose an archive for every Steam depot.")
                choices[depot] = {"asset": release_asset_name(name), "archive_pin": pin}
            if len({choice["asset"] for choice in choices.values()}) != len(choices):
                raise ValueError("Choose a distinct archive for each Steam depot.")
            source = {"kind": "github-depots", "repository": project["github_repository"],
                      "tag": validate_release_tag(tag), "depots": choices}
        elif latest or tag or asset:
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
            if archive_pin:
                source["archive_pin"] = archive_pin
        elif project.get("github_attest"):
            raise ReleaseImportError("Choose a GitHub release archive. This destination requires a verified attestation.")
        elif project.get("archive_root"):
            source = {"kind": "archive"}
        elif not (project.get("build_root") or project["repository"]):
            raise ValueError("Configure a completed export or shared ZIP directory first")
        if remember:
            updated = remember_archive_selection(project, source, remember)
            if updated != project:
                publishing.store.put(db, "projects", updated)
                revision = project_revision(updated)
        return _queue_preparation(publishing, db, project_id, revision, source)


def remember_archive_selection(project: dict, source: dict, remember: str, *, keep_matching: bool = False) -> dict:
    def filename(name: str) -> str:
        pattern = suggest_asset_pattern(name, source["tag"]) if remember == "versioned" else ""
        if not pattern and "{" in name:
            raise ReleaseImportError("This archive filename cannot be saved as a pattern. Prepare it for this build only.")
        return release_asset_pattern(pattern or name)

    if source["kind"] == "github":
        if keep_matching and expand_asset_pattern(project.get("github_asset", ""), source["tag"]) == source["asset"]:
            return project
        return {**project, "github_asset": filename(source["asset"])}
    saved = project.get("github_depot_assets", {}) if keep_matching else {}
    mappings = {depot: saved.get(depot, "") if expand_asset_pattern(saved.get(depot, ""), source["tag"]) == selected["asset"]
                else filename(selected["asset"]) for depot, selected in source["depots"].items()}
    if len(set(mappings.values())) != len(mappings):
        raise ReleaseImportError("Save a distinct filename or version pattern for each Steam depot.")
    return {**project, "github_depot_assets": mappings}


def _queue_preparation(publishing: Publishing, db, project_id: str, revision: str, source: dict) -> dict:
    pending = db.execute("""SELECT document FROM records WHERE kind='preparations'
        AND json_extract(document,'$.project')=? AND json_extract(document,'$.restore_archive') IS NULL
        AND json_extract(document,'$.state') IN ('queued','running') LIMIT 1""", (project_id,)).fetchone()
    if pending:
        request = json.loads(pending[0])
        if request["project_revision"] == revision and request["source"] == source:
            return request
        raise ValueError("Wait for this project's current preparation")
    record = {"id": publishing.store.new_id(), "project": project_id, "project_revision": revision,
              "source": source, "state": "queued", "created": now()}
    return publishing.store.put(db, "preparations", record)


def queue_rollout_preparation(publishing: Publishing, db, project: dict, revision: str, tag: str) -> dict:
    """Queue the destination's saved source inside the rollout transaction."""
    if tag and project.get("github_depot_assets"):
        source = _mapped_depot_source(project, tag)
    elif tag and project.get("github_asset"):
        source = {"kind": "github", "repository": project["github_repository"], "tag": tag,
                  "asset": project["github_asset"], "pattern": True}
    elif not tag and not (project.get("github_attest") or project.get("extra_depots")):
        if project.get("archive_root"):
            source = {"kind": "archive"}
        elif project.get("build_root") or project["repository"]:
            source = {"kind": "directory"}
        else:
            raise ValueError("Each destination needs a completed build source")
    else:
        raise ValueError("Save the GitHub release archive for each destination")
    return _queue_preparation(publishing, db, project["id"], revision, source)


def retry_preparation(publishing: Publishing, failed_id: str) -> dict:
    """Queue the saved GitHub selection under the original destination revision."""
    with publishing.store.transaction() as db:
        previous = publishing.store.get(db, "preparations", failed_id)
        project = publishing.store.get(db, "projects", previous["project"])
        revision = project_revision(project)
        source = previous.get("retry_source")
        if previous["state"] != "failed" or not source or revision != previous["project_revision"]:
            raise ValueError("Select a failed archive preparation for the current destination")
        return _queue_preparation(publishing, db, project["id"], revision, source)


def _pin_retry(request: dict) -> None:
    if "job" in request or "restore_archive" in request:
        return
    source = request["source"]
    if source["kind"] == "github":
        if "asset_id" in source:
            request["retry_source"] = {key: source[key] for key in ("kind", "repository", "tag", "asset")}
            request["retry_source"]["archive_pin"] = digest(source)
        elif "archive_pin" in source:
            request["retry_source"] = source
    elif source["kind"] == "github-depots":
        if all("asset_id" in archive for archive in source["depots"].values()):
            request["retry_source"] = {
                **source, "depots": {depot: {"asset": archive["asset"], "archive_pin": digest(archive)}
                                     for depot, archive in source["depots"].items()},
            }
        elif not source.get("pattern"):
            request["retry_source"] = source


def queue_archive_restore(publishing: Publishing, artifact_id: str, *, db=None) -> dict:
    with (publishing.store.transaction() if db is None else nullcontext(db)) as db:
        artifact = publishing.store.get(db, "artifacts", artifact_id)
        project = publishing.store.get(db, "projects", artifact["project"])
        if not retained_archives(artifact) or artifact["project_revision"] != project_revision(project):
            raise ReleaseImportError("Select a retained GitHub archive for the current destination settings.")
        pending = db.execute("""SELECT document FROM records WHERE kind='preparations'
            AND json_extract(document,'$.restore_archive')=?
            AND json_extract(document,'$.state') IN ('queued','running') LIMIT 1""", (artifact_id,)).fetchone()
        if pending:
            return json.loads(pending[0])
        request_id = publishing.store.new_id()
        record = {"id": request_id, "project": project["id"], "project_revision": artifact["project_revision"],
                  "source": artifact["source"], "restore_archive": artifact_id, "state": "queued", "created": now()}
        return publishing.store.put(db, "preparations", record)


def _paths(publishing: Publishing, request: dict) -> tuple[Path, Path]:
    name = identifier(request["id"])
    return publishing.store.root / "imports" / name, publishing.store.root / "artifacts" / name


def queue_github_check(publishing: Publishing, db, job: dict) -> bool:
    if db.execute("""SELECT 1 FROM records WHERE kind='preparations'
        AND json_extract(document,'$.project')=? AND json_extract(document,'$.restore_archive') IS NULL
        AND json_extract(document,'$.state') IN ('queued','running') LIMIT 1""",
                  (job["project"],)).fetchone():
        return False
    project = publishing.store.get(db, "projects", job["project"])
    source = {"kind": "github", "repository": project.get("github_repository", ""), "tag": "",
              "asset": project.get("github_asset", ""), "pattern": True}
    if project.get("github_depot_assets"):
        source = _mapped_depot_source(project)
    elif project.get("github_prerelease"):
        source["prerelease"] = True
    record = {"id": publishing.store.new_id(), "project": job["project"], "project_revision": job["project_revision"],
              "source": source, "state": "queued", "created": now(), "job": job["id"], "job_revision": job.get("revision", 0)}
    publishing.store.put(db, "preparations", record)
    return True


def _current_job(publishing: Publishing, db, request: dict) -> dict | None:
    job = publishing.store.get(db, "jobs", request["job"])
    if job["state"] == "enabled" and job.get("revision", 0) == request["job_revision"]:
        return job
    return None


def _finish(publishing: Publishing, db, request: dict, *, unchanged: bool = False, waiting: bool = False,
            retry: GitHubRetry | None = None) -> None:
    request.pop("resolved_source", None)
    retained = request.pop("depot_archives", {})
    if retained and request.get("artifact") != request["id"]:
        for storage in retained.values():
            queue_archive_cleanup(publishing.store, db, storage)
    for partial in request.pop("restore_parts", []):
        queue_archive_cleanup(publishing.store, db, partial)
    storage = request.pop("archive_storage", None)
    if storage and request.get("artifact") != storage["id"]:
        exists = db.execute("SELECT 1 FROM records WHERE kind='artifacts' AND id=?", (storage["id"],)).fetchone()
        if exists:
            request.update(state="prepared", artifact=storage["id"], message="Ready to upload.")
        else:
            queue_archive_cleanup(publishing.store, db, storage)
    if "job" in request:
        job = _current_job(publishing, db, request)
        if job is None:
            db.execute("DELETE FROM records WHERE kind='preparations' AND id=?", (request["id"],))
            return
        job["last_checked"] = now()
        if retry is None:
            job.pop("transient_failures", None)
        if request["state"] == "prepared" or unchanged:
            job["last_source"] = request["source"]
            if request["state"] == "prepared":
                job["last_build"] = {"id": request["artifact"], "version": request["source"]["tag"]}
            job["failures"] = 0
            job.pop("last_error", None)
        elif retry is not None:
            attempts = job["transient_failures"] = min(job.get("transient_failures", 0) + 1, 7)
            job.update(failures=0, last_error=str(retry),
                       next_at=max(job["next_at"], retry.retry_at, job["last_checked"] + 60 * 2 ** (attempts - 1)))
        else:
            job["failures"] = 0 if waiting else job["failures"] + 1
            job["last_error"] = request["message"]
            if job["failures"] >= 3:
                publishing._stop_job(db, job, "paused")
        publishing.store.put(db, "jobs", job)
        if unchanged or waiting or retry is not None:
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
        running = [json.loads(row[0]) for row in db.execute("""SELECT document FROM records
            WHERE kind='preparations' AND json_extract(document,'$.state')='running'""")]
    for request in running:
        if resolved := request.get("resolved_source"):
            request["source"] = resolved
        staging, destination = _paths(publishing, request)
        if staging.exists():
            shutil.rmtree(staging)
        with publishing.store.transaction() as db:
            exists = db.execute("SELECT 1 FROM records WHERE kind='artifacts' AND id=?", (request["id"],)).fetchone()
            if exists and request["source"]["kind"] in {"github", "github-depots"}:
                request["source"] = publishing.store.get(db, "artifacts", request["id"])["source"]
        if exists:
            request.update(state="prepared", artifact=request["id"], message="Ready to upload.")
        else:
            if destination.exists():
                shutil.rmtree(destination)
            request.update(state="failed", message="Preparation was interrupted. Prepare the build again.")
            _pin_retry(request)
        with publishing.store.transaction() as db:
            _finish(publishing, db, request)


def allow_separate_preparation_worker(publishing: Publishing) -> None:
    """Call while holding worker.lock to exclude pre-upgrade shared workers."""
    with publishing.store.transaction() as db:
        publishing.store.put(db, "settings", {"id": "separate-preparation-worker"})


def work_preparations(publishing: Publishing) -> None:
    from lib.publishing.release_workflow import upload_prepared
    from lib.publishing.steam_preview import work_steam_preview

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
        while (upload_prepared(publishing) or work_check(publishing) or work_preparation(publishing) or work_preview(publishing)
               or work_steam_preview(publishing)):
            pass
        clean_release_archives(publishing.store)


def _import_github(publishing: Publishing, project: dict, request: dict, job: dict | None = None) -> dict | None:
    source = request["source"]
    if source["kind"] == "github-depots":
        metadata, token = resolve_depot_archives(publishing.home, source["repository"], source["tag"], source["depots"],
                                                private=project.get("github_private", False), patterns=source.get("pattern", False),
                                                prerelease=source.get("prerelease", False))
    else:
        metadata, token = resolve_release(publishing.home, source["repository"], source["tag"], source["asset"],
                                          private=project.get("github_private", False), prerelease=source.get("prerelease", False),
                                          pattern=source.get("pattern", False), scheduled=job is not None,
                                          archive_pin=source.get("archive_pin", ""))
    if "job" not in request:
        request["resolved_source"] = metadata
        # Preserve the resolved archive even if the worker stops mid-download.
        with publishing.store.transaction() as db:
            publishing.store.put(db, "preparations", request)
    request["source"] = metadata
    artifact = {"id": request["id"], "project": project["id"], "project_revision": request["project_revision"],
                "source": metadata, "build_id": metadata["tag"], "created": now()}
    with publishing.store.transaction() as db:
        if job and _current_job(publishing, db, request) is None:
            return None
        if job and job.get("last_source") == metadata:
            return None
        existing = publishing._matching_prepared(db, artifact)
        if existing and existing.get("github_provenance") and not project.get("github_attest"):
            return existing
    provenance = release_provenance(publishing.home, metadata, project, token)
    if existing and project.get("github_attest") and (previous := existing.get("github_provenance")):
        if previous["commit"] != provenance["commit"]:
            raise ReleaseImportError("The tag moved after this archive was verified. Choose an archive attested for the new commit.")
        return existing
    if provenance:
        artifact["github_provenance"] = provenance
    if existing and not project.get("github_attest"):
        if provenance:
            with publishing.store.transaction() as db:
                if current := publishing._matching_prepared(db, artifact):
                    current.setdefault("github_provenance", provenance)
                    return publishing.store.put(db, "artifacts", current)
        else:
            return existing
    if metadata["kind"] == "github-depots":
        return _prepare_depots(publishing, project, request, artifact, source, token, job)
    if project.get("github_storage"):
        return _retain_github(publishing, project, request, artifact, job, source, token)

    staging, destination = _paths(publishing, request)
    private_directory(staging.parent)
    staging.mkdir(mode=0o700)
    try:
        archive = staging / "release.archive"
        _download_archive(publishing, project, metadata, archive, token)
        _verify_provenance(publishing, project, artifact, metadata, archive)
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
        return publishing._save_prepared(project, artifact, job=job)
    finally:
        shutil.rmtree(staging)


def _download_archive(publishing: Publishing, project: dict, metadata: dict, archive: Path, token: str) -> str:
    _, current = _release_request(publishing.home, bool(project.get("github_private")),
                                  lambda credential: download_release(metadata, credential, archive), token=token)
    return current


def _verify_provenance(publishing: Publishing, project: dict, artifact: dict, metadata: dict, archive: Path,
                       *, depot: str = "") -> None:
    if project.get("github_attest"):
        provenance = artifact["github_provenance"]
        workflow = project.get("github_workflow", "")
        runs = verify_archive(publishing.home, archive, metadata, provenance["commit"], workflow)
        provenance.setdefault("verified", {})[depot or "archive"] = runs
        provenance["required_workflow"] = workflow


def _prepare_depots(publishing: Publishing, project: dict, request: dict, artifact: dict, selector: dict, token: str,
                    job: dict | None) -> dict:
    staging, destination = _paths(publishing, request)
    private_directory(staging.parent)
    staging.mkdir(mode=0o700)
    mount = project.get("github_storage")
    kept = False
    payload = staging / "payload" if mount else destination
    try:
        private_directory(payload.parent)
        payload.mkdir(mode=0o700)
        files_left, bytes_left = MAX_FILES, MAX_BYTES
        with ExitStack() as opened:
            if mount:
                root, fd = opened.enter_context(release_storage(mount, create=True))
            for depot, metadata in artifact["source"]["depots"].items():
                if mount:
                    storage = {"mount": mount, "id": publishing.store.new_id(),
                               "private": bool(project.get("github_private")), "unwrap": bool(project.get("github_unwrap"))}
                    request.setdefault("depot_archives", {})[depot] = storage
                    with publishing.store.transaction() as db:
                        publishing.store.put(db, "preparations", {**request, "source": selector})
                    archive = root / retained_name(storage["id"], partial=True)
                else:
                    archive = staging / "release.archive"
                token = _download_archive(publishing, project, metadata, archive, token)
                # The archive path on a mounted share uses /proc/self/fd. A
                # subprocess needs its parent's descriptor path to read it.
                verify_path = Path(f"/proc/{os.getpid()}/fd/{fd}") / archive.name if mount else archive
                _verify_provenance(publishing, project, artifact, metadata, verify_path, depot=depot)
                extracted = private_directory(payload / depot)
                count, size = extract_release_archive(archive, extracted, metadata["asset"],
                                                      max_files=files_left, max_bytes=bytes_left)
                if not count:
                    raise ReleaseImportError("Every Steam depot archive must contain at least one file.")
                files_left -= count
                bytes_left -= size
                if project.get("github_unwrap"):
                    unwrap_release(extracted)
                if mount:
                    archive.rename(root / retained_name(storage["id"]))
                    os.fsync(fd)
                else:
                    archive.unlink()
        entries = scan(payload)
        artifact.update(entries=entries, digest=digest(entries))
        if mount:
            artifact["depot_archives"] = request["depot_archives"]
        else:
            artifact["snapshot"] = str(payload)
        saved = publishing._save_prepared(project, artifact, job=job)
        kept = saved["id"] == artifact["id"]
        return saved
    finally:
        shutil.rmtree(staging)
        if not mount and not kept and destination.exists():
            shutil.rmtree(destination)


def _retain_github(publishing: Publishing, project: dict, request: dict, artifact: dict, job: dict | None,
                   selector: dict, token: str) -> dict:
    metadata = artifact["source"]
    storage = {"mount": project["github_storage"], "id": request["id"], "private": bool(project.get("github_private"))}
    if project.get("github_unwrap"):
        storage["unwrap"] = True
    with release_storage(storage["mount"], create=True) as (root, fd):
        request["archive_storage"] = storage
        with publishing.store.transaction() as db:
            publishing.store.put(db, "preparations", {**request, "source": selector})
        temporary = root / retained_name(storage["id"], partial=True)
        _download_archive(publishing, project, metadata, temporary, token)
        _verify_provenance(publishing, project, artifact, metadata,
                           Path(f"/proc/{os.getpid()}/fd/{fd}") / temporary.name)
        temporary.rename(root / retained_name(storage["id"]))
        os.fsync(fd)
    with unpack_retained_release(storage, metadata, publishing.store.root / "archive-work/github") as payload:
        entries = scan(payload)
        artifact.update(archive_storage=storage, entries=entries, digest=digest(entries))
        return publishing._save_prepared(project, artifact, job=job)


def _restore_archive(publishing: Publishing, project: dict, request: dict) -> dict:
    with publishing.store.transaction() as db:
        artifact = publishing.store.get(db, "artifacts", request["restore_archive"])
    if artifact.get("depot_archives"):
        for depot, storage in artifact["depot_archives"].items():
            partial = {"id": publishing.store.new_id(), "mount": storage["mount"], "partial_only": True}
            request.setdefault("restore_parts", []).append(partial)
            with publishing.store.transaction() as db:
                publishing.store.put(db, "preparations", request)
            with release_storage(storage["mount"], create=True) as (root, fd):
                temporary = root / retained_name(partial["id"], partial=True)
                try:
                    redownload_release(publishing.home, artifact["source"]["depots"][depot], temporary,
                                       private=storage["private"])
                except GitHubRetry:
                    raise
                except ReleaseImportError as exc:
                    raise ReleaseImportError(str(exc) + " Restore the exact archive from backup if GitHub no longer has it.") from None
                temporary.rename(root / retained_name(storage["id"]))
                os.fsync(fd)
        with publishing.store.transaction() as db:
            artifact = publishing.store.get(db, "artifacts", artifact["id"])
            artifact.pop("archive_needs_restore", None)
            return publishing.store.put(db, "artifacts", artifact)
    storage = artifact["archive_storage"]
    metadata = artifact["source"]
    # Retried restores use their own staging path and leave a previously
    # verified copy in place until the replacement is fully checked.
    with release_storage(storage["mount"], create=True) as (root, fd):
        request["archive_storage"] = {"id": request["id"], "mount": storage["mount"], "partial_only": True}
        with publishing.store.transaction() as db:
            publishing.store.put(db, "preparations", request)
        temporary = root / retained_name(request["id"], partial=True)
        try:
            redownload_release(publishing.home, metadata, temporary,
                               private=storage.get("private", bool(project.get("github_private"))))
        except GitHubRetry:
            raise
        except ReleaseImportError as exc:
            raise ReleaseImportError(str(exc) + " Restore the exact bytes from backup if the original asset is no longer available.") from None
        temporary.rename(root / retained_name(storage["id"]))
        os.fsync(fd)
    with publishing.store.transaction() as db:
        # Promotions can share the same archive. Clear the recovery hint for
        # every build pointing to the exact bytes just replaced.
        rows = db.execute("""SELECT document FROM records WHERE kind='artifacts'
            AND json_extract(document,'$.archive_storage.id')=?
            AND json_extract(document,'$.archive_needs_restore')=1""", (storage["id"],)).fetchall()
        for row in rows:
            restored = json.loads(row[0])
            restored.pop("archive_needs_restore", None)
            publishing.store.put(db, "artifacts", restored)
    return artifact


def work_preparation(publishing: Publishing) -> bool:
    with publishing.store.transaction() as db:
        pending = db.execute("""SELECT document FROM records WHERE kind='preparations'
            AND json_extract(document,'$.state')='queued' ORDER BY rowid ASC LIMIT 1""").fetchone()
        if not pending:
            return False
        request = json.loads(pending[0])
        request.update(state="running", started=now())
        publishing.store.put(db, "preparations", request)
    unchanged = waiting = False
    retry = None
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
        if "restore_archive" in request:
            artifact = _restore_archive(publishing, project, request)
        elif request["source"]["kind"] in {"github", "github-depots"}:
            artifact = _import_github(publishing, project, request, job)
        else:
            artifact = publishing.prepare(request["project"], request=request)
        unchanged = artifact is None
        if artifact is not None:
            message = "The archive was restored." if "restore_archive" in request else "Ready to upload."
            request.update(state="prepared", artifact=artifact["id"], message=message)
    except ReleaseImportError as exc:
        retry = exc if isinstance(exc, GitHubRetry) else None
        waiting = isinstance(exc, (ReleasePending, ArchiveMountPending))
        request.update(state="failed", message=str(exc))
        if not isinstance(exc, ArchiveSelectionChanged):
            _pin_retry(request)
    except (OSError, ValueError, RuntimeError, http.client.HTTPException, zipfile.BadZipFile, NotImplementedError):
        request.update(state="failed", message="Could not prepare the build. Check the completed export or archive contents, file permissions and free space.")
        _pin_retry(request)
    with publishing.store.transaction() as db:
        _finish(publishing, db, request, unchanged=unchanged, waiting=waiting, retry=retry)
    return True

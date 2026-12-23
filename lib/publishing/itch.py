"""Read-only itch.io channel observations for recorded Butler uploads."""

from __future__ import annotations

from contextlib import ExitStack, nullcontext
import json
from pathlib import Path
import re
import subprocess

from lib.publishing.workflow import Publishing, project_revision, target
from lib.publishing.archive import archive_backed, stage_archive
from lib.publishing.auth import credential_paths, environment, executable
from lib.publishing.release_storage import RetainedArchiveError
from lib.publishing.store import PublishingBusy, file_lock, now, private_directory, safe_text
from lib.streamed_process import run_captured, run_streamed

_POLL_INTERVALS = (15, 30, 60, 120, 240)
_POLL_WINDOW = sum(_POLL_INTERVALS)
_POLL_RESULTS = {"started", "queued", "processing", "reported", "not-reported", "channel-missing"}


def status_build_id(run: dict) -> str:
    if run["operation"] != "upload" or run["project_config"]["provider"] != "butler":
        return ""
    if run["state"] in {"unknown", "uploaded-unverified"}:
        build_id = run.get("itch_assigned_build_id", "")
    elif run["state"] in {"uploaded", "operator-confirmed"}:
        build_id = run.get("receipt", "")
    else:
        return ""
    if isinstance(build_id, str) and re.fullmatch(r"[1-9][0-9]{0,18}", build_id) and int(build_id) < 2**63:
        return build_id
    return ""


def _native_build_id(value: object) -> bool:
    return type(value) is int and 0 < value < 2**63


def assigned_build_id(line: bytes, channel: str) -> str:
    if b'"buildCreated"' not in line:
        return ""
    try:
        entry = json.loads(line)
    except ValueError:
        return ""
    if (isinstance(entry, dict) and entry.get("type") == "buildCreated"
            and entry.get("channel") == channel and _native_build_id(entry.get("buildId"))):
        return str(entry["buildId"])
    return ""


def queue_check(publishing: Publishing, run_id: str, *, db=None) -> None:
    with (publishing.store.transaction() if db is None else nullcontext(db)) as db:
        run = publishing.store.get(db, "runs", run_id)
        if not status_build_id(run):
            raise ValueError("Select an itch.io upload with a numeric BuildID")
        if run.get("itch_check", {}).get("state") not in {"queued", "running"}:
            run["itch_check"] = {"state": "queued", "requested": now()}
            publishing.store.put(db, "runs", run)


def rollout_channel_status(run: dict) -> str:
    """Distinguish a known blocked build from one that needs manual verification."""
    check = run.get("itch_check", {}).get("state")
    if check in {"queued", "running"}:
        return "checking"
    observation = run.get("itch_observation", {})
    result = observation.get("result")
    # A failed refresh retains the last observation as evidence. Keep known
    # blockers, but don't present an earlier success as fresh verification.
    if result == "current" and check == "failed":
        return "unverified"
    if result in {"current", "failed"}:
        return result
    if result in {"started", "queued", "processing", "reported"}:
        return "processing"
    if result == "not-reported" and observation.get("head_build_id"):
        return "different-build"
    return "unverified"


def follow_uploaded_build(run: dict) -> None:
    if run["state"] == "uploaded" and status_build_id(run) and not run.get("itch_check"):
        run["itch_check"] = {"state": "queued", "requested": now(), "automatic": True}


def failed_check(run: dict) -> dict | None:
    build_id = status_build_id(run)
    check = run.get("itch_check", {})
    observation = run.get("itch_observation", {})
    if (build_id and check.get("state") == "observed" and observation.get("result") == "failed"
            and observation.get("build_id", run.get("receipt")) == build_id
            and check.get("finished") == observation["at"]):
        return observation
    return None


def allow_retry_from_panel(publishing: Publishing, run_id: str, observed_at: str, principal: str, *, db=None) -> None:
    # The nonblocking provider lease also allows callers to hold the state transaction first.
    with file_lock(publishing.store.root / "butler.lock"), (
        publishing.store.transaction() if db is None else nullcontext(db)
    ) as db:
        run = publishing.store.get(db, "runs", run_id)
        observation = failed_check(run)
        if observation is None or str(observation["at"]) != observed_at:
            raise ValueError("Check the itch.io BuildID again before allowing another upload")
        if db.execute("DELETE FROM dispatches WHERE identity=? AND run=?", (run["identity"], run_id)).rowcount != 1:
            raise ValueError("This upload no longer owns the retry reservation")
        run.update(state="processing-failed", retry_authorized_by=safe_text(principal, limit=80),
                   retry_authorized_at=now(), message="An operator recorded the processing failure and allowed another upload.")
        publishing.store.put(db, "runs", run)


def _reported_build(channel: dict, key: str) -> tuple[int, str]:
    if key not in channel:
        return 0, ""
    record = channel[key]
    if (not isinstance(record, dict) or not _native_build_id(record.get("id"))
            or not isinstance(record.get("state"), str)):
        raise ValueError("Invalid Butler channel build")
    return record["id"], record["state"]


def _butler_result(output: str) -> dict:
    results = []
    for line in output.splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict) and entry.get("type") == "result":
            results.append(entry.get("value"))
    if len(results) != 1 or not isinstance(results[0], dict):
        raise ValueError("Unexpected Butler response")
    return results[0]


def _status_channels(output: str, owner_game: str) -> list[dict]:
    result = _butler_result(output)
    if result.get("target") != owner_game:
        raise ValueError("Unexpected Butler status response")
    channels = result.get("channels")
    if not isinstance(channels, list) or any(not isinstance(item, dict) for item in channels):
        raise ValueError("Unexpected Butler channel response")
    return channels


def channel_observation(output: str, destination: str, build_id: int) -> dict:
    owner_game, channel_name = destination.split(":")
    channels = _status_channels(output, owner_game)
    if not channels:
        return {"result": "channel-missing"}
    if len(channels) != 1 or channels[0].get("name") != channel_name:
        raise ValueError("Unexpected Butler channel response")
    head, head_state = _reported_build(channels[0], "head")
    pending, pending_state = _reported_build(channels[0], "pending")
    result = "not-reported"
    if head == build_id and head_state == "completed":
        result = "current"
    elif pending == build_id or head == build_id:
        matched_state = pending_state if pending == build_id else head_state
        result = matched_state if matched_state in {"queued", "processing", "started", "failed"} else "reported"
    return {"result": result, "head_build_id": str(head) if head else ""}


def _butler_status(publishing: Publishing, destination: str) -> str | None:
    with file_lock(private_directory(publishing.store.root) / "butler.lock"):
        credentials = credential_paths("butler", publishing.home)
        if not credentials.is_file():
            return None
        command = [executable("butler", publishing.home), "-i", str(credentials), "--json", "status", destination]
        result = run_captured(command, timeout=20, max_bytes=128 * 1024, cwd=str(publishing.home),
                              env=environment(publishing.home), capture_stderr=False)
    result.check_returncode()
    return result.stdout


def list_channels(publishing: Publishing, game: str) -> list[dict] | None:
    target(game + ":web", "butler")
    output = _butler_status(publishing, game)
    if output is None:
        return None
    channels = {}
    for channel in _status_channels(output, game):
        name = channel.get("name")
        if not isinstance(name, str):
            continue
        try:
            target(game + ":" + name, "butler")
        except ValueError:
            continue
        builds = {}
        for key in ("head", "pending"):
            try:
                build_id, state = _reported_build(channel, key)
            except ValueError:
                continue
            if build_id:
                record = channel[key]
                version = record.get("userVersion") or str(record.get("version", ""))
                try:
                    version = safe_text(version, limit=80)
                    version.encode("utf-8")
                except ValueError:
                    version = ""
                try:
                    state = safe_text(state, limit=40)
                    state.encode("utf-8")
                except ValueError:
                    state = ""
                builds[key] = {"id": build_id, "state": state, "version": version}
        channels[name] = {"name": name, **builds}
    return list(channels.values())


def queue_preview(publishing: Publishing, artifact_id: str) -> None:
    with publishing.store.transaction() as db:
        artifact = publishing.store.get(db, "artifacts", artifact_id)
        project = publishing.store.get(db, "projects", artifact["project"])
        if (project["provider"] != "butler" or artifact.get("invalid_snapshot") or artifact.get("archive_needs_restore")
                or artifact["project_revision"] != project_revision(project)):
            raise ValueError("Prepare a current itch.io build before comparing files.")
        if artifact.get("itch_preview", {}).get("state") not in {"queued", "running"}:
            artifact["itch_preview"] = {"state": "queued", "requested": now()}
            publishing.store.put(db, "artifacts", artifact)


def _push_preview(publishing: Publishing, project: dict, artifact: dict, lease: int) -> dict:
    root = publishing.store.root
    destination = project["target"]
    with ExitStack() as stack:
        identity = credential_paths("butler", publishing.home)
        if not identity.is_file():
            raise ValueError("Sign in to itch.io in Accounts.")
        if archive_backed(artifact):
            workdir = root / "archive-work" / "itch-preview"
            payload = stack.enter_context(stage_archive(artifact, workdir))
        else:
            publishing.verify_snapshot(artifact)
            payload = Path(artifact["snapshot"])
        if len(artifact["entries"]) == 1:
            name = artifact["entries"][0]["path"]
            if "/" not in name and name.lower().endswith(".zip"):
                raise ValueError("Prepare the unzipped game files first.")
        command = [executable("butler", publishing.home), "-i", str(identity), "--json", "push-preview",
                   str(payload), destination, "--changes-only"]
        # Butler emits one log per changed entry. Keep only its structured result.
        results = []

        def receive(line: str) -> None:
            if '"result"' not in line:
                return
            try:
                entry = json.loads(line)
            except ValueError:
                return
            if isinstance(entry, dict) and entry.get("type") == "result":
                if results or not isinstance(entry.get("value"), dict):
                    raise ValueError("Unexpected Butler comparison response")
                results.append(entry["value"])

        if run_streamed(command, timeout=600, on_output=receive, cwd=str(publishing.home),
                        env=environment(publishing.home), discard_stderr=True, pass_fds=(lease,)) or not results:
            raise ValueError("Butler comparison did not complete")
    data = results[0]
    comparison = data.get("comparison")
    kinds = ("new", "modified", "deleted", "same")
    if (data.get("channel") != destination.split(":")[1] or type(data.get("hasParent")) is not bool
            or not isinstance(comparison, dict) or any(type(comparison.get(kind)) is not int
                or not 0 <= comparison[kind] <= 2**31 - 1 for kind in kinds)):
        raise ValueError("Unexpected Butler comparison")
    parent = data.get("parentBuildId") if data["hasParent"] else None
    if data["hasParent"] and not _native_build_id(parent):
        raise ValueError("Unexpected Butler comparison baseline")
    examples = {}
    top = data.get("topChangedFiles")
    if isinstance(top, dict):
        for kind in kinds[:3]:
            values = top.get(kind)
            if isinstance(values, list):
                names = []
                for item in values[:5]:
                    try:
                        name = safe_text(item.get("path"), limit=360)
                        name.encode("utf-8")
                        names.append(name)
                    except (AttributeError, ValueError):
                        continue
                examples[kind] = names
    return {"state": "observed", "parent": parent, "counts": {kind: comparison[kind] for kind in kinds}, "examples": examples}


def work_preview(publishing: Publishing) -> bool:
    with publishing.store.transaction() as db:
        row = db.execute("""SELECT document FROM records WHERE kind='artifacts'
            AND json_extract(document,'$.itch_preview.state') IN ('queued','running')
            ORDER BY json_extract(document,'$.itch_preview.requested') LIMIT 1""").fetchone()
        if row is None:
            return False
        artifact = json.loads(row[0])
    with ExitStack() as locks:
        needs_restore = False
        try:
            lease = locks.enter_context(file_lock(publishing.store.root / "butler.lock"))
            with publishing.store.transaction() as db:
                artifact = publishing.store.get(db, "artifacts", artifact["id"])
                artifact["itch_preview"]["state"] = "running"
                publishing.store.put(db, "artifacts", artifact)
                project = publishing.store.get(db, "projects", artifact["project"])
            if (project["provider"] != "butler" or artifact["project_revision"] != project_revision(project)
                    or artifact.get("invalid_snapshot") or artifact.get("archive_needs_restore")):
                raise ValueError("Prepare or restore a current itch.io build before comparing files.")
            outcome = _push_preview(publishing, project, artifact, lease)
        except PublishingBusy:
            return False
        except RetainedArchiveError:
            needs_restore = True
            outcome = {"state": "failed", "message": "Restore the retained archive before comparing files."}
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
            outcome = {"state": "failed", "message": "Could not compare files. Check your Butler version, sign-in, and retained build, then run the comparison again."}
        with publishing.store.transaction() as db:
            current = publishing.store.get(db, "artifacts", artifact["id"])
            current["itch_preview"].update(outcome, finished=now())
            if needs_restore:
                current["archive_needs_restore"] = True
            publishing.store.put(db, "artifacts", current)
    return True


def _observe(publishing: Publishing, run: dict, build_id: str) -> dict:
    destination = target(run["project_config"]["target"], "butler")
    output = _butler_status(publishing, destination)
    if output is None:
        return {"state": "failed", "message": "Sign in to itch.io in Accounts, then check again."}
    return {"state": "observed", **channel_observation(output, destination, int(build_id))}


def work_check(publishing: Publishing) -> bool:
    # The preparation lease admits one worker. Repeating an interrupted status
    # query is safe, so running checks can be reclaimed here.
    with publishing.store.transaction() as db:
        row = db.execute("""
            SELECT document FROM records WHERE kind='runs'
            AND (json_extract(document,'$.itch_check.state')='running'
                 OR (json_extract(document,'$.itch_check.state')='queued'
                     AND COALESCE(json_extract(document,'$.itch_check.next_at'),0)<=?))
            ORDER BY json_extract(document,'$.itch_check.requested') LIMIT 1
            """, (now(),)).fetchone()
        if row is None:
            return False
        run = json.loads(row[0])
        check = run["itch_check"]
        check["state"] = "running"
        publishing.store.put(db, "runs", run)
    build_id = status_build_id(run)
    try:
        outcome = _observe(publishing, run, build_id)
    except PublishingBusy:
        # A comparison, upload or sign-in can hold the provider lease for
        # longer than the processing observation window.
        with publishing.store.transaction() as db:
            current = publishing.store.get(db, "runs", run["id"])
            if (status_build_id(current) == build_id
                    and current.get("itch_check", {}).get("requested") == check["requested"]):
                current["itch_check"].update(state="queued", next_at=now() + _POLL_INTERVALS[0], waiting_for_butler=True)
                publishing.store.put(db, "runs", current)
        return True
    except RuntimeError:
        outcome = {"state": "failed", "message": "Finish any Butler operation, confirm Butler is installed, then check again."}
    except (OSError, ValueError, subprocess.SubprocessError):
        outcome = {"state": "failed", "message": "Could not read itch.io status. Verify the session in Accounts and update Butler if needed."}
    with publishing.store.transaction() as db:
        current = publishing.store.get(db, "runs", run["id"])
        if (status_build_id(current) != build_id
                or current.get("itch_check", {}).get("requested") != check["requested"]):
            # Reconciliation can close or change this check while Butler runs.
            return True
        finished = now()
        check = current["itch_check"]
        check.update(state=outcome["state"], finished=finished)
        check.pop("next_at", None)
        check.pop("message", None)
        waited_for_butler = check.pop("waiting_for_butler", False)
        if outcome["state"] == "failed":
            check["message"] = outcome["message"]
        else:
            current["itch_observation"] = {"at": finished, "build_id": build_id, "result": outcome["result"],
                                           "head_build_id": outcome.get("head_build_id", "")}
        attempt = check.get("attempt", 0)
        if check.get("automatic") and (outcome["state"] == "failed" or outcome.get("result") in _POLL_RESULTS):
            if waited_for_butler and not attempt:
                check["window_started"] = finished
            if attempt < len(_POLL_INTERVALS) and finished - check.get("window_started", check["requested"]) < _POLL_WINDOW:
                check.update(state="queued", next_at=finished + _POLL_INTERVALS[attempt], attempt=attempt + 1)
            else:
                check["automatic_ended"] = True
        publishing.store.put(db, "runs", current)
    return True

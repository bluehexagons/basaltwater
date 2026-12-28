"""Private manual desktop evidence, separate from project-owned assertions."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import os
from pathlib import Path
import secrets
import re
import stat
import subprocess

from desktop.observations import compact_capture
from desktop.qa_artifacts import clock, retained_directory, stamp
from lib.atomic_io import read_json_file, write_json_atomic
from lib.streamed_process import run_captured
from lib.validation import validate_filesystem_path, validate_no_control_characters

EVENT_LIMIT = 500
CAPTURE_BYTES_LIMIT = 64 * 1024 * 1024 + 1024


def capture_digest(fd: int) -> str:
    """Hash bounded, stable PNG file bytes without moving the descriptor offset."""
    before = os.fstat(fd)
    if (not stat.S_ISREG(before.st_mode) or before.st_uid != os.getuid()
            or before.st_mode & 0o077 or not 0 < before.st_size <= CAPTURE_BYTES_LIMIT):
        raise ValueError("Capture must be a private owned regular file within the PNG size limit")
    digest = hashlib.sha256()
    offset = 0
    while offset < before.st_size:
        block = os.pread(fd, min(1024 * 1024, before.st_size - offset), offset)
        if not block:
            raise ValueError("Capture changed while hashing")
        digest.update(block)
        offset += len(block)
    after = os.fstat(fd)
    if (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (after.st_size, after.st_mtime_ns, after.st_ctime_ns):
        raise ValueError("Capture changed while hashing")
    return digest.hexdigest()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _directory() -> Path:
    return retained_directory("desktop-evidence")


def revision(project: str) -> dict:
    """Observe Git without project hooks, filesystem monitors or index writes."""
    result = {"commit": None, "dirty": None}
    environment = {"PATH": "/usr/bin:/bin", "LC_ALL": "C", "GIT_OPTIONAL_LOCKS": "0",
                   "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"}
    prefix = ["/usr/bin/git", "-c", "core.fsmonitor=false", "-C", project]
    try:
        head = run_captured([*prefix, "rev-parse", "--verify", "HEAD"], timeout=2, max_bytes=1024, env=environment)
        status = run_captured([*prefix, "status", "--porcelain", "--untracked-files=normal"],
                              timeout=2, max_bytes=65536, env=environment)
        if head.returncode == 0 and re.fullmatch(r"[0-9a-f]{40,64}", head.stdout.strip()):
            result["commit"] = head.stdout.strip()
        if status.returncode == 0:
            result["dirty"] = bool(status.stdout)
    except (OSError, RuntimeError, subprocess.SubprocessError):
        pass
    return result


def recording_project(project: str) -> str:
    """Resolve an existing project directory shared by controller and recorder."""
    if not isinstance(project, str):
        raise ValueError("Evidence project must be an absolute existing directory")
    validate_filesystem_path(project, must_exist=True)
    path = Path(project)
    if not path.is_absolute() or not path.is_dir():
        raise ValueError(f"Evidence project must be an absolute existing directory: {path}")
    return str(path.resolve(strict=True))


def _development_launch_refused(action: str | None, result: dict) -> bool:
    return action == "development" and result.get("state") == "not-launched"


class Recorder:
    def __init__(self, project: str, generation: str, *, launches: dict | None = None):
        project = recording_project(project)
        self.path = _directory() / f"{secrets.token_hex(16)}.json"
        self.launch_baseline = set(launches or {})
        self.data = {"schema_version": 1, "project": project, "generation": generation,
                     "started_at": _now(), "finished_at": None, "finalized": False,
                     "clock": clock(), "started_monotonic_ns": stamp()["monotonic_ns"],
                     "revision_start": revision(project), "revision_end": None,
                     "events": [], "events_truncated": False, "renderer": None,
                     "tasks": [], "task_inventory_truncated": False}
        self.save()

    def save(self):
        write_json_atomic(str(self.path), self.data, mode=0o600)

    def capacity(self) -> dict:
        remaining = max(0, EVENT_LIMIT - len(self.data["events"]))
        threshold = max(1, EVENT_LIMIT // 10)
        state = ("truncated" if self.data["events_truncated"] else "full" if remaining == 0
                 else "low" if remaining <= threshold else "available")
        result = {"artifact": str(self.path), "events": len(self.data["events"]), "event_limit": EVENT_LIMIT,
                  "remaining_events": remaining, "events_truncated": self.data["events_truncated"],
                  "headroom": state, "rotation_recommended": state != "available",
                  "warning_at_remaining_events": threshold}
        if state != "available":
            result["warning"] = ("Recorder history is truncated; preserve uncertainty. " if state == "truncated" else "") + (
                "At a safe checkpoint, finish this recording, start a new segment and link both in the same run ledger. "
                "closeout --previous is only for rechecking the same recording.")
        return result

    def attach_playtest(self, task: dict) -> str:
        if task["project"] != self.data["project"]:
            raise ValueError("Active recorder belongs to another project")
        attached = self.data.setdefault("attached_playtests", [])
        if task["task"] in attached:
            return str(self.path)
        if len(attached) >= 50:
            raise ValueError("Recorder has 50 attached playtests; finish it before launching another")
        attached.append(task["task"])
        try:
            self.save()
        except OSError:
            attached.pop()
            raise
        return str(self.path)

    def event(self, payload: dict, result: dict | None):
        action = payload.get("action")
        if action not in ("input", "element", "exec", "screenshot", "launch-status", "control", "development"):
            return
        if len(self.data["events"]) >= EVENT_LIMIT:
            self.data["events_truncated"] = True
        else:
            row = {"action": action, **stamp(), "outcome": "returned" if result is not None else "uncertain"}
            if action == "screenshot":
                row["attempted_output"] = payload.get("output")
                row["related_input_id"] = payload.get("related_input_id")
            # Never record text, key values, argv, element content or portal tokens.
            for key in ("kind", "x", "y", "to_x", "to_y", "dx", "dy", "duration_ms", "button", "hold_ms", "operation", "observation_id", "input_id"):
                if key in payload:
                    row[key] = payload[key]
            if action == "input" and payload.get("kind") == "touch":
                from desktop.pointer_gestures import plan_summary
                try:
                    row["touch_plan"] = plan_summary(payload)
                except ValueError:
                    row["touch_plan"] = {"validation": "invalid"}
            if result is not None:
                row["result"] = compact_capture(result) if action == "screenshot" else {
                    key: result[key] for key in ("pid", "launch", "returncode", "state", "generation",
                        "task", "unit", "directory", "log", "report", "elapsed_seconds", "session_generation",
                        "input_completed_at", "input_completed_monotonic_ns", "observation_id",
                        "input_received_at", "input_received_monotonic_ns", "input_dispatch_at", "input_dispatch_monotonic_ns",
                        "submitted_characters", "completion_unknown",
                        "touch_frames_completed", "touch_contacts_released", "touch_frame_completed_monotonic_ns",
                        "capture_freshness",
                        "input_id", "reason", "dispatch_stage", "input_delivery") if key in result}
                if "error" in result:
                    refused = result.get("input_delivery") == "not-sent" or _development_launch_refused(action, result)
                    row["outcome"] = "refused" if refused else "uncertain"
                    row["result"]["failure_detail"] = str(result["error"])[:512]
            self.data["events"].append(row)
        self.save()

    def finish(self, launches: dict, *, reason: str = "finished") -> dict:
        self.data["finished_at"] = _now()
        self.data["finished_monotonic_ns"] = stamp()["monotonic_ns"]
        self.data["recording_end_reason"] = reason
        self.data["native_launches"] = [{"launch": token, "pid": process.pid, "returncode": process.poll()}
                                        for token, process in launches.items() if token not in self.launch_baseline]
        self.save()
        return {"artifact": str(self.path), "events": len(self.data["events"]),
                "events_truncated": self.data["events_truncated"], "finalized": False}


def _load_record(path: str) -> dict:
    from desktop.development import TASK_ID
    validate_filesystem_path(path, must_exist=True)
    artifact = Path(path)
    if artifact.parent != _directory() or not TASK_ID.fullmatch(artifact.stem) or artifact.suffix != ".json":
        raise ValueError("Expected a desktop evidence artifact")
    info = artifact.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("Evidence must be an owned private regular file")
    data = read_json_file(path, max_bytes=8 * 1024 * 1024)
    if (not isinstance(data, dict) or type(data.get("schema_version")) is not int or data["schema_version"] != 1
            or not all(key in data for key in ("project", "started_at", "finished_at", "events", "events_truncated", "tasks", "renderer"))
            or not isinstance(data["events"], list) or len(data["events"]) > EVENT_LIMIT
            or any(not isinstance(row, dict) for row in data["events"])
            or type(data["events_truncated"]) is not bool
            or not isinstance(data["tasks"], list) or len(data["tasks"]) > 50
            or any(not isinstance(row, dict) or not isinstance(row.get("task"), str)
                   or not TASK_ID.fullmatch(row["task"]) for row in data["tasks"])):
        raise ValueError("Invalid or unsupported desktop evidence record")
    playtests = data.get("attached_playtests", [])
    if (not isinstance(playtests, list) or len(playtests) > 50
            or any(not isinstance(task, str) or not TASK_ID.fullmatch(task) for task in playtests)):
        raise ValueError("Invalid attached playtest identities")
    return data


def project_from_recording(path: str) -> str:
    """Reuse the project path from a finished, owned recorder artifact."""
    from desktop.development import parse_task_timestamp

    data = _load_record(path)
    if data["finished_at"] is None:
        raise ValueError("Finish the previous recording before reusing its project")
    parse_task_timestamp(data["finished_at"])
    project = recording_project(data["project"])
    if project != data["project"]:
        raise ValueError("The recorded project path now resolves to a different location")
    return project


def verify(path: str, *, retention: list[list[str]] | None = None) -> dict:
    """Check recorded capture file bytes without input, finalization or repairs."""
    return _verify_captures(path, _load_record(path), retention=retention)


def _verify_captures(path: str, data: dict, *, retention: list[list[str]] | None = None) -> dict:
    from desktop import evidence_retention
    evictions, pins = evidence_retention.load(retention if retention is not None else [])
    counts = {"verified": 0, "expected_evicted": 0, "missing": 0, "mismatched": 0, "unverified": 0, "image_less": 0}
    uncertain = 0
    uncertain_details = []
    uncertain_by_action = {}
    problems = []
    for index, row in enumerate(data["events"]):
        action = row.get("action")
        result = row.get("result")
        result = result if isinstance(result, dict) else {}
        # Older recorders also labeled explicit pre-launch refusals as uncertain.
        if row.get("outcome") == "uncertain" and not _development_launch_refused(action, result):
            uncertain += 1
            label = (
                action if action in ("input", "element", "exec", "screenshot", "launch-status", "control", "development")
                else "unknown"
            )
            uncertain_by_action[label] = uncertain_by_action.get(label, 0) + 1
            if len(uncertain_details) < 10:
                detail = {"event_index": index, "action": label}
                for key in ("reason", "dispatch_stage", "input_delivery"):
                    value = result.get(key)
                    detail[key] = value[:128] if isinstance(value, str) else None
                uncertain_details.append(detail)
        if action != "screenshot":
            continue
        output, expected = result.get("output"), result.get("artifact_sha256")
        state, detail = "unverified", "Capture has no valid PNG file hash or path (older or uncertain recording)"
        if not isinstance(output, str):
            state, detail = "image_less", "Capture event has no saved image path; never infer input delivery or replay safety"
        if (isinstance(output, str) and isinstance(expected, str)
                and re.fullmatch(r"[0-9a-f]{64}", expected)):
            try:
                validate_filesystem_path(output)
                if not Path(output).is_absolute() or Path(output).suffix.lower() != ".png":
                    raise ValueError("Expected an absolute PNG path")
                fd = os.open(output, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                try:
                    actual = capture_digest(fd)
                finally:
                    os.close(fd)
                state = "verified" if actual == expected else "mismatched"
                detail = "PNG file bytes differ from the recorded hash"
            except FileNotFoundError:
                if evidence_retention.matches(evictions, result):
                    state, detail = "expected_evicted", "Pinned wait receipt declares this exact capture evicted"
                else:
                    state, detail = "missing", "Recorded capture is unavailable"
            except (OSError, ValueError) as exc:
                detail = str(exc)[:256]
        counts[state] += 1
        if state not in ("verified", "expected_evicted") and len(problems) < 10:
            problems.append({"event_index": index, "output": output if isinstance(output, str) else None,
                             "state": state, "detail": detail})
    checked = sum(counts.values())
    failures = checked - counts["verified"] - counts["expected_evicted"]
    return {"artifact": path, "checked": checked, "counts": counts,
            "healthy": checked > 0 and failures == 0 and uncertain == 0 and not data["events_truncated"],
            "uncertain_events": uncertain, "retention_receipts": pins,
            "uncertain_by_action": uncertain_by_action, "uncertain_event_details": uncertain_details,
            "uncertain_event_details_truncated": uncertain > len(uncertain_details),
            "events_truncated": data["events_truncated"], "finalized": data.get("finalized") is True,
            "problems": problems, "problems_truncated": failures > len(problems),
            "scope": "Retained PNG bytes, explicitly pinned wait evictions and event uncertainty/truncation only; evicted bytes, game outcome, pixel decoding and task logs not verified"}


def closeout(path: str, *, extras: list[str], derivatives: list[str], output: str | None = None,
             previous: str | None = None, processes: list[list[str]] | None = None,
             retention: list[list[str]] | None = None) -> dict:
    """Save a new inventory receipt; never repair a journal, move media or stop apps."""
    from desktop.qa_artifacts import file_digest, new_bundle, observe_process_identity, parse_process_identities

    if len(extras) > 50 or len(derivatives) > 16:
        raise ValueError("Closeout accepts at most 50 extra PNGs and 16 derivative manifests")
    resources = [observe_process_identity(pid, ticks) for pid, ticks in parse_process_identities(processes or [])]
    data = _load_record(path)
    checked = _verify_captures(path, data, retention=retention)
    captures = [row.get("result", {}).get("output") for row in data["events"]
                if row.get("action") == "screenshot" and isinstance(row.get("result"), dict)]
    originals = sorted({name for name in captures if isinstance(name, str)})
    extra_rows = []
    extra_capture_states = {"observed": 0, "unavailable": 0}
    for name in dict.fromkeys(extras):
        validate_filesystem_path(name)
        if not Path(name).is_absolute() or Path(name).suffix.lower() != ".png":
            raise ValueError("Extra captures require absolute PNG paths")
        try:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            try:
                digest = capture_digest(fd)
            finally:
                os.close(fd)
            extra_rows.append({"path": name, "sha256": digest, "state": "observed", "already_recorded": name in originals})
            extra_capture_states["observed"] += 1
        except (OSError, ValueError) as exc:
            extra_rows.append({"path": name, "state": "unavailable", "detail": str(exc)[:300], "already_recorded": name in originals})
            extra_capture_states["unavailable"] += 1
    derived_rows = []
    unavailable_manifests = []
    derivative_media_states = {"verified": 0, "mismatched": 0, "unavailable": 0}
    for name in dict.fromkeys(derivatives):
        try:
            manifest = read_json_file(name, max_bytes=65536)
        except OSError as exc:
            unavailable_manifests.append({"path": name, "detail": str(exc)[:300]})
            continue
        kind = manifest.get("kind") if isinstance(manifest, dict) else None
        if kind == "literal-crop":
            entries = (("source", "source.png"), ("derivative", "crop.png"))
        elif (kind == "reviewed-crop" and type(manifest.get("schema_version")) is int
              and manifest["schema_version"] == 1 and manifest.get("review") == "operator-reviewed"):
            entries = (("derivative", "crop.png"),)
        else:
            raise ValueError("Expected a literal-crop or reviewed-crop manifest; optional audio remains separate")
        media = []
        for key, filename in entries:
            entry = manifest.get(key)
            if not isinstance(entry, dict) or entry.get("artifact") != filename:
                raise ValueError("Invalid derivative media reference")
            media_path = Path(name).absolute().parent / filename
            try:
                # Reuse bounded stable hashing; no full source is exported here.
                fd = os.open(media_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                try:
                    digest = capture_digest(fd)
                finally:
                    os.close(fd)
                state = "verified" if digest == entry.get("sha256") else "mismatched"
                media.append({"path": str(media_path), "role": key, "state": state, "sha256": digest})
            except (OSError, ValueError) as exc:
                state = "unavailable"
                media.append({"path": str(media_path), "role": key, "state": state, "detail": str(exc)[:300]})
            derivative_media_states[state] += 1
        derived_rows.append({"artifact": name, "kind": kind, "media": media})
    previous_receipt = None
    if previous is not None:
        validate_filesystem_path(previous, must_exist=True)
        prior = read_json_file(previous, max_bytes=4 * 1024 * 1024)
        if not isinstance(prior, dict) or prior.get("kind") != "desktop-closeout" or prior.get("recording") != path:
            raise ValueError("--previous must be a closeout.json for the SAME recording; link different recording segments with evidence run checkpoint --artifact")
        previous_receipt = {"artifact": previous, "sha256": file_digest(Path(previous))}
    receipt = {"schema_version": 1, "kind": "desktop-closeout", "created": stamp(), "recording": path,
               "ownership": {"project": data["project"], "generation": data.get("generation"),
                             "task_owner": "not-recorded; link this recorder in the controller-owned run ledger"},
               "previous_receipt": previous_receipt, "verification": checked,
               "recording_finished": data.get("finished_at") is not None, "finalized": data.get("finalized") is True,
               "canonical_capture_paths": originals, "extra_captures": extra_rows, "derivatives": derived_rows,
               "extra_capture_states": extra_capture_states, "unavailable_derivative_manifests": unavailable_manifests,
               "derivative_media_states": derivative_media_states,
               "resources": resources,
               "counts": {"recorded_png_paths": len(originals), "capture_events": checked["checked"],
                          "image_less_events": checked["counts"]["image_less"],
                          "extra_png_paths": sum(not row.get("already_recorded", False) for row in extra_rows),
                          "derivative_bundles": len(derived_rows),
                          "unavailable_derivative_manifests": len(unavailable_manifests),
                          "source_copies": sum(row["kind"] == "literal-crop" for row in derived_rows),
                          "derived_media": len(derived_rows)},
               "resource_state": "selected-identities-only" if resources else "not-observed; finalization snapshots do not prove current process exit",
               "limit": "No media moved/deleted, process stopped, game outcome or normal exit inferred. Inspect exact live process/start identities separately."}
    folder = new_bundle(output)
    write_json_atomic(str(folder / "closeout.json"), receipt, mode=0o600)
    return {"artifact": str(folder / "closeout.json"), "counts": receipt["counts"],
            "derivative_media_states": derivative_media_states, "extra_capture_states": extra_capture_states,
            "recording_finished": receipt["recording_finished"], "finalized": receipt["finalized"],
            "verification": checked, "resources": resources,
            "resource_state": receipt["resource_state"], "previous_receipt": previous_receipt}


def finalize(path: str, *, tasks: list[str], renderer: str | None) -> dict:
    """Collect supervised task status outside the portal's short request budget."""
    from desktop.development import TASK_ID, list_tasks, parse_task_timestamp, task_status
    data = _load_record(path)
    for timestamp in (data["started_at"], data["finished_at"]):
        if not isinstance(timestamp, str) or len(timestamp) > 40 or datetime.fromisoformat(timestamp).tzinfo is None:
            raise ValueError("Finish recording before finalizing evidence; timestamps must include timezones")
    if parse_task_timestamp(data["started_at"]) > parse_task_timestamp(data["finished_at"]):
        raise ValueError("Recording finish time must not precede its start")
    if len(tasks) > 50 or any(not isinstance(task, str) or not TASK_ID.fullmatch(task) for task in tasks):
        raise ValueError("Attach at most 50 valid task identifiers")
    if renderer is not None:
        validate_no_control_characters(renderer, "Observed renderer")
        if not renderer or len(renderer) > 512:
            raise ValueError("Observed renderer must contain 1–512 characters")
    listing = list_tasks(data["project"], since=data["started_at"], until=data["finished_at"])
    automatic = [row["task"] for row in listing["tasks"]]
    previous = [row["task"] for row in data["tasks"]]
    selected = list(dict.fromkeys([*data.get("attached_playtests", []), *tasks, *previous, *automatic]))
    inventory = {
        "task_inventory_truncated": listing["truncated"] or len(selected) > 50,
        "task_inventory_scan_truncated": listing.get("scan_truncated", False),
        "task_inventory_matches_truncated": listing.get("matches_truncated", False),
        "task_inventory_selection_truncated": len(selected) > 50,
        "task_inventory_records_skipped": listing.get("records_skipped", 0),
    }
    data.update(inventory)
    snapshots = []
    for task in selected[:50]:
        try:
            snapshot = task_status(task)
            if snapshot["project"] != data["project"]:
                raise ValueError("Attached task belongs to another project")
            snapshots.append(snapshot)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            snapshots.append({"task": task, "state": "unverified", "error": str(exc)[:512]})
    data.update(tasks=snapshots, renderer=({"value": renderer, "source": "operator-observed"} if renderer else data["renderer"]),
                revision_end=revision(data["project"]), finalized=True, finalized_at=_now())
    write_json_atomic(path, data, mode=0o600)
    return {"artifact": path, "events": len(data["events"]), "events_truncated": data["events_truncated"],
            "tasks": [{"task": row["task"], "state": row["state"]} for row in snapshots],
            **inventory, "finalized": True}

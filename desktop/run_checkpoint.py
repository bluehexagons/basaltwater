"""Controller-written run clocks and checkpoints; no scheduler or desktop input."""

from __future__ import annotations

from datetime import datetime, timedelta
import hashlib
import os
import json
from pathlib import Path
import stat
from statistics import median

from desktop.qa_artifacts import clock, new_bundle, stamp
from lib.atomic_io import parse_json, read_json_file, write_bytes_atomic, write_json_atomic
from lib.operation_state import OperationStateStore
from lib.validation import validate_filesystem_path, validate_no_control_characters

MAX_BRIEF_BYTES = 1024 * 1024
EVENT_LIMIT = 1000
MAX_BYTES = 4 * 1024 * 1024
EVENTS = ("checkpoint", "suspend", "resume", "context", "policy", "finish")
DELIVERIES = ("not-sent", "completed", "partial", "unknown")


def _label(value: str, label: str, maximum: int = 128) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= maximum:
        raise ValueError(f"{label} requires 1–{maximum} characters")
    validate_no_control_characters(value, label)
    return value


def _seconds(value: int | None) -> None:
    if value is not None and (type(value) is not int or not 1 <= value <= 30 * 86400):
        raise ValueError("Timing limits require integer seconds from 1 to 2592000")


def _worker_failure(event: str, failure: dict) -> None:
    if (event != "context" or not isinstance(failure, dict)
            or failure.get("worker_state") not in ("stopped", "running", "unknown")
            or failure.get("input_delivery") not in DELIVERIES):
        raise ValueError("Worker failure requires a context, a reported worker state and input delivery")
    _label(failure.get("category"), "Provider failure category")
    for key in ("checkpoint", "last_action"):
        if key not in failure:
            continue
        record = failure[key]
        if not isinstance(record, dict):
            raise ValueError("Invalid worker recovery reference")
        validate_filesystem_path(record.get("path"))
        digest = record.get("sha256")
        if (not Path(record["path"]).is_absolute() or not isinstance(digest, str) or len(digest) != 64
                or any(char not in "0123456789abcdef" for char in digest)):
            raise ValueError("Worker recovery references need an absolute path and SHA-256")
        if key == "last_action":
            delivery = record.get("input_delivery")
            if delivery not in DELIVERIES or failure["input_delivery"] not in (delivery, "unknown"):
                raise ValueError("Action receipt disagrees with the reported delivery")


def _recovery_record(filename: str, *, action: bool = False) -> dict:
    from desktop.decision_audit import _input
    from desktop.record_bundles import _read

    content = _read(filename, MAX_BYTES, private=True)
    data = parse_json(content)
    if not isinstance(data, dict):
        raise ValueError("Worker recovery references require a private JSON object")
    path = Path(filename).absolute()
    if any((parent / ".git").exists() for parent in path.parents):
        raise ValueError("Keep worker recovery records outside Git")
    reference = {"path": str(path), "sha256": hashlib.sha256(content).hexdigest()}
    if action:
        explicit = _input(data)
        reference["input_delivery"] = explicit.get("input_delivery")
    return reference


def _check_recovery(recovery: dict | None, pending_input_id: str | None) -> dict:
    """Check only the last failure's pinned private records. Never infer current authority."""
    from desktop.decision_audit import _input
    from desktop.record_bundles import _read

    failure = recovery["worker_failure"] if recovery else {}
    result = {"recorded": recovery is not None, "reported_worker_state": failure.get("worker_state", "unknown"),
              "reported_delivery": failure.get("input_delivery", "unknown"),
              "last_receipt_delivery": "unknown", "pending_input_match": "unverified",
              "application_effect": "unknown", "current_control": "unverified",
              "fresh_observation_required": True, "input_authority": False}
    for key in ("checkpoint", "last_action"):
        pin = failure.get(key)
        if pin is None:
            result[key] = "not_pinned"
            continue
        try:
            path = Path(pin["path"])
            if any((parent / ".git").exists() for parent in path.parents):
                raise ValueError("Recovery records must remain outside Git")
            raw = _read(path, MAX_BYTES, private=True)
            if hashlib.sha256(raw).hexdigest() != pin["sha256"]:
                result[key] = "mismatched"
                continue
            data = parse_json(raw)
            if not isinstance(data, dict):
                raise ValueError("Expected a private JSON object")
            if key == "last_action":
                action = _input(data)
                if action.get("input_delivery") != pin["input_delivery"]:
                    result[key] = "mismatched"
                    continue
                result["last_receipt_delivery"] = pin["input_delivery"]
                identity = action.get("input_id")
                if pending_input_id is not None and isinstance(identity, str) and identity.strip():
                    result["pending_input_match"] = "matched" if identity == pending_input_id else "different"
            result[key] = "verified"
        except (OSError, ValueError, RuntimeError):
            result[key] = "unavailable"
    return result


def _read_brief(filename: str, expected: str | None) -> bytes:
    from desktop.record_bundles import _read

    content = _read(filename, MAX_BRIEF_BYTES)
    if expected is not None and hashlib.sha256(content).hexdigest() != expected:
        raise ValueError("Brief changed or digest incorrect. Review the selected instructions before starting")
    if b"\x00" in content or not content.decode("utf-8").strip():
        raise ValueError("Expected a nonempty UTF-8 brief")
    return content


def _brief_status(path: Path, pin: dict) -> dict:
    from desktop.record_bundles import _read

    # Never open a path supplied by the ledger or re-read the working directory.
    try:
        content = _read(path.with_name("brief.md"), MAX_BRIEF_BYTES, private=True)
    except (OSError, ValueError):
        state = "unavailable"
    else:
        matches = len(content) == pin["bytes"] and hashlib.sha256(content).hexdigest() == pin["sha256"]
        state = "verified" if matches else "mismatched"
    return {**pin, "state": state}


def _path(artifact: str) -> Path:
    validate_filesystem_path(artifact, must_exist=True)
    path = Path(artifact).absolute()
    if path != path.resolve() or path.name != "run.json":
        raise ValueError("Expected a canonical private run.json path")
    for item in (path, path.parent):
        info = item.lstat()
        if info.st_uid != os.getuid() or info.st_mode & 0o077 or not (
                stat.S_ISREG(info.st_mode) if item == path else stat.S_ISDIR(info.st_mode)):
            raise ValueError("Run state requires private owned regular files/directories")
    if any((parent / ".git").exists() for parent in path.parents):
        raise ValueError("Keep run state outside Git")
    return path


def _next_review(row: dict, due: int | None, interval: int | None) -> tuple[int | None, int | None]:
    if row.get("review_seconds") is not None:
        interval = row["review_seconds"]
        due = row["monotonic_ns"] + interval * 10**9
    elif row["event"] == "checkpoint" and due is not None:
        due = row["monotonic_ns"] + interval * 10**9
    return due, interval


def _load(path: Path) -> dict:
    data = read_json_file(str(path), max_bytes=MAX_BYTES)
    if (not isinstance(data, dict) or type(data.get("schema_version")) is not int or data["schema_version"] not in (1, 2)
            or data.get("kind") != "desktop-run" or not isinstance(data.get("clock"), dict)
            or not isinstance(data.get("events"), list) or not 1 <= len(data["events"]) <= EVENT_LIMIT):
        raise ValueError("Invalid/unsupported run record; preserve it for inspection")
    _label(data.get("run_id"), "Run ID")
    _label(data.get("match_id"), "Match ID")
    if "brief" in data:
        pin = data["brief"]
        if (not isinstance(pin, dict) or set(pin) != {"artifact", "sha256", "bytes"} or pin["artifact"] != "brief.md"
                or type(pin["bytes"]) is not int or not 0 < pin["bytes"] <= MAX_BRIEF_BYTES
                or not isinstance(pin["sha256"], str) or len(pin["sha256"]) != 64
                or any(char not in "0123456789abcdef" for char in pin["sha256"])):
            raise ValueError("Invalid run brief reference")
    if "workspace" in data:
        from desktop.research_workspace import validate
        validate(data["workspace"], data.get("brief"))
    previous, suspended, finished = -1, False, False
    review_due, review_interval = None, None
    for index, row in enumerate(data["events"]):
        if (not isinstance(row, dict) or row.get("event") not in ("start", *EVENTS)
                or type(row.get("monotonic_ns")) is not int or row["monotonic_ns"] < max(0, previous)):
            raise ValueError("Invalid run event clocks; preserve the record")
        expected = {
            "previous_gap_seconds": (row["monotonic_ns"] - previous) / 10**9 if index else None,
            "checkpoint_late_seconds": max(0, (row["monotonic_ns"] - review_due) / 10**9)
                if review_due is not None else None,
        }
        for key, value in expected.items():
            # Missing legacy metadata stays unknown; present metadata must agree
            # with the original event clocks and policy, before this event resets it.
            if key not in row:
                continue
            matches = row[key] is None if value is None else type(row[key]) in (int, float) and row[key] == value
            if not matches:
                raise ValueError(f"Inconsistent saved {key} at events[{index}] ({row['event']}); "
                                 f"expected {value!r} from saved clocks/policy; preserve the record")
        previous = row["monotonic_ns"]
        _label(row.get("at"), "Event UTC")
        try:
            utc = datetime.fromisoformat(row["at"])
        except ValueError as exc:
            raise ValueError("Invalid run event UTC; preserve the record") from exc
        if utc.utcoffset() != timedelta(0):
            raise ValueError("Run event requires an explicit UTC timestamp; preserve the record")
        _label(row.get("phase"), "Phase")
        _seconds(row.get("review_seconds"))
        _seconds(row.get("hard_seconds"))
        for key, label, maximum in (("note", "Note", 1024), ("context", "Context ID", 128),
                                     ("game_clock_observed", "Game clock", 128)):
            if row.get(key) is not None:
                _label(row[key], label, maximum)
        references = row.get("artifacts", [])
        if not isinstance(references, list) or len(references) > 16:
            raise ValueError("Invalid run artifact references; preserve the record")
        for reference in references:
            validate_filesystem_path(reference)
            if not Path(reference).is_absolute():
                raise ValueError("Run artifact references require absolute paths")
        event = row["event"]
        if "worker_failure" in row:
            _worker_failure(event, row["worker_failure"])
        clear = row.get("clear_hard_limit", False)
        if (type(clear) is not bool or clear and (data["schema_version"] != 2
                or event != "policy" or row.get("hard_seconds") is not None)):
            raise ValueError("Invalid hard-limit clearing policy; preserve the record")
        if (finished or (event == "start") != (index == 0)
                or event == "suspend" and (suspended or not row.get("note"))
                or event == "resume" and not suspended
                or event == "context" and not row.get("context")
                or event == "policy" and (not row.get("note") or not row["note"].strip() or
                    row.get("review_seconds") is None and row.get("hard_seconds") is None and not clear)
                or event not in ("start", "policy") and
                    (row.get("review_seconds") is not None or row.get("hard_seconds") is not None)):
            raise ValueError("Invalid run event history; preserve the record")
        if event in ("suspend", "resume"):
            suspended = event == "suspend"
        finished = event == "finish"
        review_due, review_interval = _next_review(row, review_due, review_interval)
    return data


def _save(path: Path, data: dict) -> None:
    if len((json.dumps(data, indent=2) + "\n").encode("utf-8")) > MAX_BYTES:
        raise ValueError("Run reached byte capacity; preserve its original clocks/history")
    write_json_atomic(str(path), data, mode=0o600)


def _interval_summary(rows: list[dict], end: int) -> dict:
    """Attribute elapsed intervals to the phase/state established by their left event."""
    phases: dict[str, dict] = {}
    gaps = []
    suspended = False
    for index, row in enumerate(rows):
        if row["event"] in ("suspend", "resume"):
            suspended = row["event"] == "suspend"
        right = rows[index + 1]["monotonic_ns"] if index + 1 < len(rows) else end
        seconds = (right - row["monotonic_ns"]) / 10**9
        phase = phases.setdefault(row["phase"], {"wall_seconds": 0.0, "owner_wait_seconds": 0.0,
                                               "declared_active_wall_seconds": 0.0})
        phase["wall_seconds"] += seconds
        phase["owner_wait_seconds"] += seconds if suspended else 0
        phase["declared_active_wall_seconds"] += 0 if suspended else seconds
        if index + 1 < len(rows):
            gaps.append({"from_index": index, "to_index": index + 1, "phase": row["phase"],
                         "seconds": seconds, "owner_wait": suspended})
    values = [gap["seconds"] for gap in gaps]
    return {"phase_times": phases,
            "event_gaps": {"count": len(gaps), "median_seconds": median(values) if values else None,
                           "max_seconds": max(values) if values else None,
                           "longest": sorted(gaps, key=lambda gap: gap["seconds"], reverse=True)[:3],
                           "scope": "Completed ledger-event intervals, including recorded owner waits; not action latency or model time."},
            "context_changes": sum(row["event"] == "context" for row in rows)}


def _summary(data: dict, observed: dict, path: Path) -> dict:
    rows = data["events"]
    recovery = next(({"event_index": index, "phase": row["phase"],
                      "worker_failure": row["worker_failure"], "artifacts": row.get("artifacts", []),
                      "fresh_observation_required": True, "input_authority": False}
                     for index, row in reversed(list(enumerate(rows))) if "worker_failure" in row), None)
    identity = {"run_id": data["run_id"], "match_id": data["match_id"], "attempt_id": data["match_id"]}
    if "workspace" in data:
        from desktop.research_workspace import status
        identity["workspace"] = status(path.parent, data["workspace"])
        identity["brief"] = {**data["brief"], "state": identity["workspace"]["files"][0]["state"]}
    elif "brief" in data:
        identity["brief"] = _brief_status(path, data["brief"])
    comparable = bool(data["clock"].get("boot_id")) and data["clock"] == clock()
    if not comparable:
        return {**identity, "timing": "unsupported-clock",
                "last_recovery": recovery,
                "detail": "No comparable boot clock; original history preserved, no alignment or clock reset"}
    end = rows[-1]["monotonic_ns"] if rows[-1]["event"] == "finish" else observed["monotonic_ns"]
    if end < rows[-1]["monotonic_ns"]:
        raise ValueError("Run clock moved backwards")
    suspended_at, suspension = None, 0
    review_due, review_interval, hard_seconds = None, None, None
    checkpoint_lateness = []
    for row in rows:
        if row["event"] == "suspend":
            suspended_at = row["monotonic_ns"]
        elif row["event"] in ("resume", "finish") and suspended_at is not None:
            suspension += row["monotonic_ns"] - suspended_at
            suspended_at = None
        if row["event"] == "checkpoint" and review_due is not None:
            checkpoint_lateness.append(max(0, (row["monotonic_ns"] - review_due) / 10**9))
        review_due, review_interval = _next_review(row, review_due, review_interval)
        if row.get("clear_hard_limit"):
            hard_seconds = None
        elif row.get("hard_seconds") is not None:
            hard_seconds = row["hard_seconds"]
    if suspended_at is not None:
        suspension += end - suspended_at
    wall = (end - rows[0]["monotonic_ns"]) / 10**9
    return {**identity, "phase": rows[-1]["phase"],
            "started": {key: rows[0][key] for key in ("at", "monotonic_ns")}, "observed": observed,
            "events": len(rows), "remaining_events": EVENT_LIMIT - len(rows), "timing": "comparable-boot",
            "last_context": next((row for row in reversed(rows) if row["event"] == "context"), None),
            "last_recovery": recovery,
            "finished": rows[-1]["event"] == "finish", "owner_wait_suspended": suspended_at is not None,
            "wall_seconds": wall, "owner_wait_seconds": suspension / 10**9,
            "declared_active_wall_seconds": wall - suspension / 10**9,
            "since_last_event_seconds": (end - rows[-1]["monotonic_ns"]) / 10**9,
            "checkpoint_due_monotonic_ns": review_due,
            "checkpoint_remaining_seconds": max(0, (review_due - end) / 10**9) if review_due is not None else None,
            "checkpoint_late_seconds": max(0, (end - review_due) / 10**9) if review_due is not None else None,
            "checkpoint_history": {"reviewed": len(checkpoint_lateness),
                                   "late": sum(value > 0 for value in checkpoint_lateness),
                                   "max_late_seconds": max(checkpoint_lateness, default=None),
                                   "scope": "Completed checkpoints with a preceding review deadline; recomputed from saved clocks/policy, not proof of authorship."},
            "hard_limit_reached": wall >= hard_seconds if hard_seconds is not None else None,
            "hard_limit_seconds": hard_seconds, "observed_active_work_seconds": None,
            "model_reasoning_seconds": None, "tokens": None, "cost": None,
            **_interval_summary(rows, end),
            "limit": "Declared active wall includes game/tool/coordination gaps. Controller enforces limits; no scheduler or input authority."}


def start(run_id: str, match_id: str, phase: str, *, output: str | None = None,
          review_seconds: int | None = None, hard_seconds: int | None = None,
          brief: str | None = None, brief_sha256: str | None = None,
          workspace: str | None = None, subject: str | None = None,
          selection_sha256: str | None = None, store: str | None = None) -> dict:
    for value, label in ((run_id, "Run ID"), (match_id, "Match ID"), (phase, "Phase")):
        _label(value, label)
    _seconds(review_seconds)
    _seconds(hard_seconds)
    selection = (workspace, subject, selection_sha256, store)
    if any(item is not None for item in selection):
        if not all(selection) or any(item is not None for item in (brief, brief_sha256, output)):
            raise ValueError("Use --research-map, --subject, --selection-sha256 and --store together, without --brief or --output")
        from desktop import research_workspace
        output, pin, contents = research_workspace.prepare(*selection, run_id, match_id)
    if brief is None and brief_sha256 is not None:
        raise ValueError("--brief-sha256 requires --brief")
    content = _read_brief(brief, brief_sha256) if brief is not None else None
    domain, observed = clock(), stamp()
    if domain.get("boot_id") is None:
        raise ValueError("No comparable boot clock; run timing is unsupported on this platform")
    path = new_bundle(output) / "run.json"
    data = {"schema_version": 1, "kind": "desktop-run", "run_id": run_id, "match_id": match_id, "clock": domain,
            "events": [{"event": "start", "phase": phase, **observed,
                        "review_seconds": review_seconds, "hard_seconds": hard_seconds}]}
    with OperationStateStore(str(path)).ownership():
        if workspace is not None:
            research_workspace.save(path.parent, pin, contents)
            data["workspace"] = pin
            data["brief"] = {key: pin["files"][0][key] for key in ("artifact", "sha256", "bytes")}
        elif content is not None:
            write_bytes_atomic(str(path.with_name("brief.md")), content, mode=0o600)
            data["brief"] = {"artifact": "brief.md", "sha256": hashlib.sha256(content).hexdigest(), "bytes": len(content)}
        _save(path, data)
    return {"artifact": str(path), **_summary(data, observed, path)}


def update(artifact: str, event: str = "show", *, phase: str | None = None, note: str | None = None,
           context: str | None = None, review_seconds: int | None = None, hard_seconds: int | None = None,
           artifacts: list[str] | None = None, game_clock: str | None = None, clear_hard_limit: bool = False,
           expect_events: int | None = None, worker_failure: list[str] | None = None,
           worker_checkpoint: str | None = None, last_action: str | None = None,
           check_recovery: bool = False, pending_input_id: str | None = None) -> dict:
    path = _path(artifact)
    if (check_recovery and event != "show") or (pending_input_id is not None and not check_recovery):
        raise ValueError("Use --pending-input-id only with run show --check-recovery")
    if pending_input_id is not None:
        _label(pending_input_id, "Pending input identity")
        if not pending_input_id.strip():
            raise ValueError("Expected a nonempty pending input identity")
    if event not in ("show", *EVENTS):
        raise ValueError("Unknown run event")
    for value, label, maximum in ((phase, "Phase", 128), (note, "Note", 1024),
                                   (context, "Context ID", 128), (game_clock, "Game clock", 128)):
        if value is not None:
            _label(value, label, maximum)
    _seconds(review_seconds)
    _seconds(hard_seconds)
    if type(clear_hard_limit) is not bool or clear_hard_limit and hard_seconds is not None:
        raise ValueError("Use either clear_hard_limit=True or positive hard_seconds, never both")
    if event == "policy" and (note is None or not note.strip() or
            review_seconds is None and hard_seconds is None and not clear_hard_limit):
        raise ValueError("Policy changes require a note with authorization/source and a timing change")
    if event == "context" and context is None:
        raise ValueError("Context changes require a context ID")
    if expect_events is not None and (event != "context" or type(expect_events) is not int or expect_events < 1):
        raise ValueError("Expected event count must be a positive integer for a context transfer")
    if event == "suspend" and note is None:
        raise ValueError("Owner-wait suspension requires an explicit reason")
    if event != "policy" and (review_seconds is not None or hard_seconds is not None or clear_hard_limit):
        raise ValueError("Timing changes require an explicit policy event")
    references = artifacts or []
    failure = None
    if (worker_checkpoint is not None or last_action is not None) and worker_failure is None:
        raise ValueError("--worker-checkpoint and --last-action require --worker-failure. "
                         "For routine context changes, attach the checkpoint or input receipt with --artifact PATH.")
    if worker_failure is not None:
        failure = dict(zip(("category", "worker_state", "input_delivery"), worker_failure, strict=True))
        if worker_checkpoint is not None:
            failure["checkpoint"] = _recovery_record(worker_checkpoint)
        if last_action is not None:
            failure["last_action"] = _recovery_record(last_action, action=True)
        _worker_failure(event, failure)
    if len(references) > 16:
        raise ValueError("Attach at most 16 artifact references per checkpoint")
    for reference in references:
        validate_filesystem_path(reference)
        if not Path(reference).is_absolute():
            raise ValueError("Artifact references require absolute paths")
    store = OperationStateStore(str(path))
    with store.observation() if event == "show" else store.ownership():
        data = _load(path)
        if expect_events is not None and len(data["events"]) != expect_events:
            raise ValueError("Run changed before handoff; inspect the current context and evidence")
        observed = stamp()
        previous = _summary(data, observed, path)
        if event == "show":
            shown = {"artifact": str(path), **previous, "latest": data["events"][-1]}
            if check_recovery:
                checked = _check_recovery(previous["last_recovery"], pending_input_id)
                shown["recovery_check"] = checked
                if any(checked[key] in ("mismatched", "unavailable") for key in ("checkpoint", "last_action")):
                    shown.update(issue="invalid_input", stage="verify_recovery", effect="none",
                                 error="A pinned recovery record is unavailable or changed. Preserve the original run.")
            return shown
        if previous["timing"] != "comparable-boot":
            raise ValueError("No comparable boot clock; cannot continue or reset this run")
        if previous["finished"] or len(data["events"]) >= EVENT_LIMIT:
            raise ValueError("Run is finished or at event capacity; preserve its original clocks/history")
        if (event == "suspend" and previous["owner_wait_suspended"] or
                event == "resume" and not previous["owner_wait_suspended"]):
            raise ValueError("Owner-wait transition contradicts the recorded state")
        row = {"event": event, **observed, "phase": phase or data["events"][-1]["phase"],
               "previous_gap_seconds": previous["since_last_event_seconds"],
               "checkpoint_late_seconds": previous["checkpoint_late_seconds"],
               "note": note, "context": context, "artifacts": references, "game_clock_observed": game_clock,
               "review_seconds": review_seconds, "hard_seconds": hard_seconds,
               **({"worker_failure": failure} if failure else {}),
               **({"clear_hard_limit": True} if clear_hard_limit else {})}
        data["events"].append(row)
        if clear_hard_limit:
            # Old readers must refuse rather than silently retain the old cap.
            data["schema_version"] = 2
        _save(path, data)
        return {"artifact": str(path), **_summary(data, observed, path), "latest": row}

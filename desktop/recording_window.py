"""Audit a capture interval in a finished native recording without desktop access."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re
from typing import NamedTuple

from desktop.evidence import EVENT_LIMIT, capture_digest
from desktop.record_bundles import _read
from lib.atomic_io import parse_json
from lib.tool_results import failure, success
from lib.validation import validate_filesystem_path

_INPUT_KINDS = ("key", "keycode", "click", "move", "drag", "text", "scroll", "touch")
_SCOPE = ("One native helper recording. Frame times measure receipt. Physical input, "
          "application behavior and process exit are unverified.")


class _Invalid(ValueError):
    """Only include fixed diagnostics and event numbers in public results."""


def _require(condition, message):
    if not condition:
        raise _Invalid(message)


def _object(value) -> dict:
    _require(isinstance(value, dict), "Expected an evidence object")
    return value


def _load(path: str, role: str, digests: dict) -> dict:
    journal = role == "recording"
    try:
        raw = _read(path, (8 if journal else 1) * 1024 * 1024, private=journal)
        digests[role] = hashlib.sha256(raw).hexdigest()
        return _object(parse_json(raw))
    except (OSError, ValueError, RuntimeError) as exc:
        raise _Invalid("Cannot read a bounded recording or receipt. Check file ownership, paths and JSON.") from exc


def _identity(value) -> str:
    _require(isinstance(value, str) and value.strip(), "Missing recording, control or event identity")
    return value


def _time(value) -> int:
    _require(type(value) is int and 0 < value < 2**63, "Expected positive monotonic nanoseconds")
    return value


class _Input(NamedTuple):
    identifier: str
    observation: str
    dispatch: int
    completed: int


def _input(result: dict, generation: str) -> _Input:
    _require(result.get("generation") == generation and result.get("input_delivery") == "completed"
             and result.get("completion_unknown", False) is False,
             "Unconfirmed input delivery or changed generation")
    marker = _Input(_identity(result.get("input_id")), _identity(result.get("observation_id")),
                    _time(result.get("input_dispatch_monotonic_ns")), _time(result.get("input_completed_monotonic_ns")))
    _require(marker.dispatch <= marker.completed, "Input completion precedes dispatch")
    return marker


def _count(result: dict, recording: str) -> int:
    capacity = _object(result.get("evidence_capacity"))
    count = capacity.get("events")
    _require(capacity.get("artifact") == recording and capacity.get("events_truncated") is False
             and type(count) is int and 0 <= count <= EVENT_LIMIT, "Inconsistent recording identity or event count")
    return count


def _endpoint(receipt: dict, events: list, recording: str) -> int:
    # Native receipts report capacity just after append. The embedded result
    # in the journal reports the count immediately before that append.
    index = _count(receipt, recording) - 1
    _require(receipt.get("ok") is True and receipt.get("error") is None and receipt.get("evidence_error") is None
             and 0 <= index < len(events), "Expected a successful capture in this recording")
    event = _object(events[index])
    source = _object(event.get("result"))
    _require(event.get("action") == "screenshot", "Expected a screenshot at the receipt index")
    for key in ("observation_id", "generation", "control_revision", "frame_received_monotonic_ns",
                "output", "artifact_sha256", "pixel_sha256", "last_input"):
        _require(key in source and key in receipt and source[key] == receipt[key],
                 f"Capture receipt differs from event {index} on {key}")
    _time(receipt["frame_received_monotonic_ns"])
    if receipt["last_input"] is not None:
        _input(_object(receipt["last_input"]), receipt["generation"])
    return index


def _origin(receipt: dict | None, index: int | None, recording: str, generation: str, prior: int, marker: _Input) -> dict:
    if receipt is None:
        _require(type(index) is int and index == prior,
                 "Select only the last recorded input before the first frame")
        return {"event": index, "source": "journal", "input_delivery": "completed", "process_wait_timed_out": None}
    _require(index is None, "Use one input reference")
    timeout = (receipt.get("ok") is False and receipt.get("stage") == "post_input_process_observation"
               and receipt.get("reason") == "process-observation-failed"
               and receipt.get("effect", "applied") == "applied"
               and _object(receipt.get("process_observation")).get("wait_timed_out") is True)
    successful = (receipt.get("ok") is True and receipt.get("error") is None
                  and _object(receipt.get("process_observation", {})).get("wait_timed_out", False) is False)
    _require(timeout or successful,
             "Expected successful input or a post-delivery process timeout")
    _require(_count(receipt, recording) == prior + 1 and _input(receipt, generation) == marker,
             "Input receipt must match the last completed input before the first frame in this segment")
    return {"event": prior, "process_wait_timed_out": timeout}


def _digest(path: Path) -> str:
    validate_filesystem_path(str(path))
    if path != path.resolve() or path.suffix.lower() != ".png":
        raise ValueError("Unsafe PNG reference")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        return capture_digest(fd)
    finally:
        os.close(fd)


def _frame_bytes(result: dict, index: int, retained: dict[int, Path]) -> bool:
    output = result.get("output")
    expected = result.get("artifact_sha256")
    _require(isinstance(output, str) and Path(output).is_absolute()
             and isinstance(expected, str) and re.fullmatch("[0-9a-f]{64}", expected),
             f"Missing original screenshot reference at event {index}")
    recovered = False
    try:
        try:
            actual = _digest(Path(output))
        except FileNotFoundError:
            if index not in retained:
                raise
            actual = _digest(retained[index])
            recovered = True
    except (OSError, RuntimeError, ValueError) as exc:
        raise _Invalid(f"Missing or unsafe private screenshot at event {index}") from exc
    _require(actual == expected, f"Screenshot digest mismatch at event {index}")
    return recovered


def _retained_paths(bindings: list, first: int, last: int, events: list) -> dict[int, Path]:
    paths = {}
    for number, path in bindings:
        _require(re.fullmatch("[0-9]{1,3}", number), "Expected a zero-based retained screenshot event number")
        index = int(number)
        _require(first <= index <= last and _object(events[index]).get("action") == "screenshot" and index not in paths,
                 "Select each retained screenshot at most once and only within the window")
        paths[index] = Path(path).absolute()
    return paths


def _audit(recording: str, before: str, after: str, from_input: str | None,
           from_input_event: int | None, retained: list) -> dict:
    digests = {}
    doc = _load(recording, "recording", digests)
    recording = str(Path(recording).absolute())
    events = doc.get("events")
    _require(type(doc.get("schema_version")) is int and doc["schema_version"] == 1
             and doc.get("finalized") is True and doc.get("recording_end_reason") == "finished"
             and doc.get("events_truncated") is False and isinstance(events, list) and 2 <= len(events) <= EVENT_LIMIT,
             "Expected a finished, finalized version 1 recording without truncation")
    clock = _object(doc.get("clock"))
    _require(clock.get("monotonic_scope") == "linux-boot", "Expected a Linux boot clock")
    _identity(clock.get("boot_id"))
    generation = _identity(doc.get("generation"))
    first = _endpoint(_load(before, "before", digests), events, recording)
    last = _endpoint(_load(after, "after", digests), events, recording)
    _require(first < last, "Select two distinct captures in order")
    receipt = _load(from_input, "from_input", digests) if from_input is not None else None
    copies = _retained_paths(retained, first, last, events)
    start = events[first]["result"]
    origin = _time(start["frame_received_monotonic_ns"])
    revision = _identity(start["control_revision"])
    previous = _time(doc.get("started_monotonic_ns"))
    frames, inputs, recovered = [], [], []
    observations, input_ids = set(), set()
    marker = last_input_index = previous_observation = None
    reference = reference_time = None

    for index, row in enumerate(events):
        event = _object(row)
        result = _object(event.get("result"))
        stamp = _time(event.get("monotonic_ns"))
        _require(event.get("outcome") == "returned" and result.get("generation") == generation
                 and result.get("error") is None and result.get("ok", True) is True,
                 f"Uncertain event or generation change at event {index}")
        if event.get("action") == "input":
            marker = _input(result, generation)
            _require(marker.identifier == event.get("input_id") and marker.identifier not in input_ids
                     and marker.observation == event.get("observation_id")
                     and (index == 0 or marker.observation == previous_observation),
                     f"Duplicate input or inconsistent observation at event {index}")
            _require(previous <= marker.dispatch <= marker.completed <= stamp, f"Unordered input at event {index}")
            input_ids.add(marker.identifier)
            last_input_index = index
            previous_observation = None
            if first < index < last:
                kind = event.get("kind")
                inputs.append({"event": index, "kind": kind if kind in _INPUT_KINDS else "other",
                               "dispatch_ms": round((marker.dispatch - origin) / 1e6, 3),
                               "completed_ms": round((marker.completed - origin) / 1e6, 3)})
        elif event.get("action") == "screenshot":
            received = _time(result.get("frame_received_monotonic_ns"))
            observation = _identity(result.get("observation_id"))
            _require(observation not in observations and result.get("evidence_error") is None
                     and _count(result, recording) == index and "last_input" in result
                     and event.get("attempted_output", result.get("output")) == result.get("output")
                     and previous <= received <= stamp, f"Inconsistent capture at event {index}")
            observations.add(observation)
            previous_observation = observation
            history = result["last_input"]
            observed = None if history is None else _input(_object(history), generation)
            if index == 0 and observed is not None:
                # Recorder rotation carries the previous segment's last input.
                _require(observed.completed <= previous, "Initial input missing from this recording")
                marker = observed
                input_ids.add(marker.identifier)
            _require(marker == observed and event.get("related_input_id") == (marker and marker.identifier),
                     f"Capture and input history disagree at event {index}")
            if first <= index <= last:
                _require(result.get("control_revision") == revision, f"Control change at event {index}")
                if index == first and (from_input is not None or from_input_event is not None):
                    if last_input_index is None or marker is None:
                        raise _Invalid("No preceding input in this segment")
                    reference = _origin(receipt, from_input_event, recording, generation, last_input_index, marker)
                    reference_time = marker.completed
                if _frame_bytes(result, index, copies):
                    recovered.append(index)
                frame = {"event": index, "offset_ms": round((received - origin) / 1e6, 3)}
                if reference_time is not None:
                    frame["since_input_completed_ms"] = round((received - reference_time) / 1e6, 3)
                frames.append(frame)
        else:
            raise _Invalid(f"Unsupported action at event {index}")
        previous = stamp

    _require(previous <= _time(doc.get("finished_monotonic_ns")), "Event outside recording lifetime")
    report = {"receipt_sha256": digests, "duration_ms": frames[-1]["offset_ms"], "frames": frames, "inputs": inputs,
              "no_recorded_input": not inputs, "retained_events": recovered, "scope": _SCOPE}
    if reference is not None:
        report["from_input"] = reference
    return report


def window(recording: str, before: str, after: str, *, from_input: str | None = None,
           from_input_event: int | None = None, expect_no_input: bool = False, retained: list | None = None) -> dict:
    """Fail closed on ambiguous history, keeping valid intervening input distinct."""
    try:
        report = _audit(recording, before, after, from_input, from_input_event, retained or [])
    except RecursionError:
        return failure("invalid_input", "Evidence nesting is too deep", stage="verify_window", effect="none")
    except _Invalid as exc:
        return failure("invalid_input", str(exc), stage="verify_window", effect="none")
    if expect_no_input and not report["no_recorded_input"]:
        return failure("intervening_input", "The helper recorded input between the frames.",
                       stage="check_expectation", effect="none", **report)
    return success(**report)

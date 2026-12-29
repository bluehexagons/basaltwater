"""Time linked native inputs and optional controller stages from saved receipts."""

from __future__ import annotations

import hashlib
import io
from pathlib import Path
import re

from desktop.evidence import CAPTURE_BYTES_LIMIT
from desktop.record_bundles import _read
from lib.atomic_io import parse_json
from lib.tool_results import failure, success
from lib.validation import validate_filesystem_path

_MAX_STEPS = 4096
_SCOPE = ("Receipt times only. Application effects, viewer delivery, other input and live control are unverified.")


class _Invalid(ValueError):
    """Diagnostics may name a validated step, never a raw path or input payload."""


def reference(parent, value):
    if not isinstance(value, str) or not value:
        raise _Invalid("Expected a receipt or artifact path")
    path = parent / value
    validate_filesystem_path(str(path))
    if path != path.resolve():
        raise _Invalid("Expected unredirected evidence paths")
    return path


def load(path):
    value = parse_json(_read(path, 1024 * 1024))
    if not isinstance(value, dict):
        raise _Invalid("Expected a JSON object")
    return value


def _verified(path, record):
    data = _read(path, CAPTURE_BYTES_LIMIT, private=True)
    if hashlib.sha256(data).hexdigest() != record["artifact_sha256"]:
        raise _Invalid("Artifact SHA-256 mismatch")
    return data


def _missing(path):
    try:
        path.lstat()
    except FileNotFoundError:
        return True
    return False


def _png(parent, record, retained, role, recovered):
    path = reference(parent, record["output"])
    if path.suffix != ".png":
        raise _Invalid("Expected a PNG reference")
    if retained and _missing(path):
        path = parent / f"retained-{role}.png"
        recovered.append(role)
    return _verified(path, record)


def _jpeg(parent, relay, preview, payload, recheck):
    path = reference(parent, relay["output"])
    if path != parent / "relay.jpg":
        raise _Invalid("Expected sibling relay.jpg")
    if not recheck or not _missing(path):
        return path, len(_verified(path, relay)), False
    quality, subsampling = relay.get("quality"), relay.get("subsampling")
    if (type(quality) is not int or not 50 <= quality <= 95
            or type(subsampling) is not int or subsampling not in (0, 2)):
        raise _Invalid("Expected recorded JPEG quality and subsampling")
    try:
        from PIL import Image
    except ImportError as exc:
        raise _Invalid("Reproducing a missing JPEG requires the visuals extra") from exc
    try:
        with Image.open(io.BytesIO(payload), formats=["PNG"]) as image:
            if (list(image.size) != preview["geometry"] or image.width * image.height > 8_000_000
                    or image.mode not in ("RGB", "RGBA") or "transparency" in image.info
                    or getattr(image, "is_animated", False)
                    or (image.mode == "RGBA" and image.getextrema()[3] != (255, 255))):
                raise _Invalid("Expected a matching opaque RGB or RGBA preview")
            rgb = image.convert("RGB")
            rgb.info.clear()
            encoded = io.BytesIO()
            rgb.save(encoded, format="JPEG", quality=quality, subsampling=subsampling, optimize=True)
    except (Image.DecompressionBombError, SyntaxError, OSError) as exc:
        raise _Invalid("Could not decode preview or reproduce working image") from exc
    if hashlib.sha256(encoded.getvalue()).hexdigest() != relay["artifact_sha256"]:
        raise _Invalid("Reproduced JPEG SHA-256 mismatch")
    return path, encoded.tell(), True


def _delivery(record):
    if (record.get("ok") is not True or record.get("input_delivery") != "completed"
            or record.get("completion_unknown", False) is not False or record.get("error") is not None):
        raise _Invalid("Expected a completed native input")
    for key in ("input_id", "observation_id", "generation"):
        if not isinstance(record[key], str) or not record[key].strip():
            raise _Invalid("Missing input identity")
    elapsed(record["input_dispatch_monotonic_ns"], record["input_completed_monotonic_ns"], "input")


def _followup(original, capture):
    observed = original["observation"]
    last = capture["last_input"]
    if (capture.get("evidence_error") is not None or capture.get("error") is not None
            or observed.get("evidence_error") is not None or last.get("completion_unknown", False) is not False
            or not isinstance(capture["control_revision"], str) or not capture["control_revision"]
            or original["observation_id"] == capture["observation_id"]
            or original["generation"] != capture["generation"]
            or any(observed[key] != capture[key] for key in (
                "observation_id", "generation", "control_revision", "frame_received_monotonic_ns",
                "output", "artifact_sha256", "last_input"))
            or observed.get("preview") != capture.get("preview")
            or any(original[key] != last[key] for key in (
                "input_id", "generation", "observation_id", "input_delivery",
                "input_dispatch_monotonic_ns", "input_completed_monotonic_ns"))):
        raise _Invalid("Input and follow-up capture disagree")
    elapsed(original["input_completed_monotonic_ns"], capture["frame_received_monotonic_ns"], "completion to frame")


def _link(original, following, capture):
    _followup(original, capture)
    if (original["input_id"] == following["input_id"] or following["observation_id"] != capture["observation_id"]
            or following["generation"] != capture["generation"]):
        raise _Invalid("Expected the next input to use the first input's follow-up observation")
    dispatch = original["input_dispatch_monotonic_ns"]
    complete = original["input_completed_monotonic_ns"]
    frame = capture["frame_received_monotonic_ns"]
    return {
        "dispatch_to_input_complete_ms": elapsed(dispatch, complete, "dispatch to input complete"),
        "input_complete_to_frame_received_ms": elapsed(complete, frame, "input complete to frame"),
        "dispatch_to_frame_received_ms": elapsed(dispatch, frame, "dispatch to frame"),
        "frame_received_to_next_dispatch_ms": elapsed(frame, following["input_dispatch_monotonic_ns"],
                                                     "frame to next dispatch"),
    }


def _native_pair(first, following, retained):
    original = load(first)
    capture = original["observation"]
    second = load(following)
    _delivery(original)
    _delivery(second)
    metrics = _link(original, second, capture)
    recovered = []
    _png(first.parent, capture, retained, "source", recovered)
    if capture.get("preview") is not None:
        _png(first.parent, capture["preview"], retained, "preview", recovered)
    if recovered:
        metrics["retained_pngs"] = recovered
    return metrics


def paired_input(path):
    runner = load(path)
    original = load(reference(path.parent, runner["receipt"]))
    mapping = load(reference(path.parent, runner["map"]))
    if runner.get("ok") is not True or mapping.get("ok") is not True or runner["delivery"] != "completed":
        raise _Invalid("expected a completed native pointer action")
    _delivery(original)
    if (mapping.get("input_sent") is not False or original["generation"] != mapping["generation"]
            or not isinstance(mapping["control_revision"], str) or not mapping["control_revision"]):
        raise _Invalid("Expected a matching passive map")
    observation = original["observation_id"]
    if observation != mapping["observation_id"]:
        raise _Invalid("input and map observation IDs must agree")
    if type(runner["dispatch_monotonic_ns"]) is not int or runner["dispatch_monotonic_ns"] != original["input_dispatch_monotonic_ns"]:
        raise _Invalid("runner and input dispatch times must agree")
    return runner, original, mapping


def elapsed(start, end, stage):
    if type(start) is not int or type(end) is not int or not 0 < start <= end < 2**63:
        raise _Invalid(f"{stage}: expected positive, ordered monotonic nanoseconds")
    return round((end - start) / 1_000_000, 3)


def viewer_timing(path, first, preview_path, geometry, ready, next_map, jpeg_path, relay_ready):
    view = load(path)
    if reference(path.parent, view["source_action"]) != first:
        raise _Invalid("Viewer must reference the first action")
    image = reference(path.parent, view["view"])
    crop = view["crop"]
    if crop is None:
        if image not in (preview_path, jpeg_path):
            raise _Invalid("Full viewer image must match the retained preview")
    else:
        if not isinstance(crop, list) or len(crop) != 4 or any(type(value) is not int for value in crop):
            raise _Invalid("Expected crop as [x, y, width, height]")
        x, y, width, height = crop
        if (x < 0 or y < 0 or width < 1 or height < 1 or x + width > geometry[0] or y + height > geometry[1]
                or not image.is_file() or image in (preview_path, jpeg_path)):
            raise _Invalid("Expected a retained crop within the preview geometry")
        geometry = [width, height]
    duration = view["viewer_elapsed_ms"]
    if type(duration) is not int or duration < 0:
        raise _Invalid("Expected a nonnegative whole-millisecond viewer duration")
    before, after = (view[f"bracket_{boundary}_monotonic_ns"] for boundary in ("before", "after"))
    before = int(before) if isinstance(before, str) and before.isdecimal() else before
    after = int(after) if isinstance(after, str) and after.isdecimal() else after
    bracket_ms = elapsed(before, after, "viewer wrapper bracket")
    if image == jpeg_path:
        elapsed(relay_ready, before, "JPEG ready to viewer")
    if (duration - 1) * 1_000_000 > after - before:
        raise _Invalid("Viewer duration exceeds its monotonic bracket, allowing one millisecond for rounding")
    return {
        "geometry": geometry,
        "crop": crop,
        "wrapper_ms": duration,
        "bracket_ms": bracket_ms,
        "runner_ready_to_bracket_start_ms": elapsed(ready, before, "runner ready to viewer bracket"),
        "bracket_end_to_next_map_start_ms": elapsed(after, next_map, "viewer bracket to next map"),
    }


def audit_pair(first, following, viewer=None, *, recheck_pruned=False, use_retained=False):
    runner, original, mapping = paired_input(first)
    next_runner, next_input, next_mapping = paired_input(following)
    capture_path = reference(first.parent, runner["capture_receipt"])
    capture = load(capture_path)
    metrics = _link(original, next_input, capture)
    if (capture.get("ok") is not True or capture["control_revision"] != mapping["control_revision"]
            or capture["control_revision"] != next_mapping["control_revision"]):
        raise _Invalid("Expected a stable control revision")
    frame = capture["frame_received_monotonic_ns"]
    ready_key = "capture_result_ready_monotonic_ns"
    artifacts_ready = original["timing"][ready_key]
    preview = capture["preview"]
    if (frame != runner["frame_received_monotonic_ns"]
            or artifacts_ready != runner["timing"][ready_key] or preview != runner["preview"]):
        raise _Invalid("Runner, input and capture records disagree on timing or preview")
    recovered = []
    _png(capture_path.parent, capture, use_retained, "source", recovered)
    payload = _png(capture_path.parent, preview, use_retained, "preview", recovered)
    original_preview = reference(capture_path.parent, preview["output"])
    geometry = preview["geometry"]
    if (not isinstance(geometry, list) or len(geometry) != 2
            or any(type(value) is not int or value < 1 for value in geometry)):
        raise _Invalid("Expected positive width and height for the retained preview")
    runner_ready = runner["controller_timing"]["preview_ready_monotonic_ns"]
    next_map = next_runner["map_cli_timing"]["cli_started_monotonic_ns"]
    next_dispatch = next_input["input_dispatch_monotonic_ns"]
    relay = runner.get("relay")
    relay_metrics = {}
    jpeg_path = None
    ready = None
    if relay is not None:
        if runner.get("view_verified") is not True or relay.get("format") not in ("jpeg", "png", "unchanged"):
            raise _Invalid("Expected a verified relay source and known format")
        if relay["format"] == "unchanged":
            if runner.get("unchanged") is not True or not relay.get("reason"):
                raise _Invalid("Missing unchanged relay reason")
            relay_metrics = {
                "relay_format": "unchanged",
                "preview_bytes": len(payload),
                "working_bytes": 0,
            }
        else:
            ready = runner["controller_timing"]["relay_ready_monotonic_ns"]
            if relay["format"] == "jpeg":
                jpeg_path, size, reproduced = _jpeg(
                    first.parent, relay, preview, payload, recheck_pruned)
                if (type(relay["bytes"]) is not int or type(relay["source_bytes"]) is not int
                        or relay["source_sha256"] != preview["artifact_sha256"] or relay["geometry"] != geometry
                        or size != relay["bytes"] or len(payload) != relay["source_bytes"]
                        or not 0 < relay["bytes"] < relay["source_bytes"]):
                    raise _Invalid("Working JPEG must match the verified preview and byte counts")
            elif not relay.get("reason"):
                raise _Invalid("Missing PNG fallback reason")
            relay_metrics = {
                "relay_format": relay["format"], "preview_bytes": len(payload),
                "working_bytes": relay["bytes"] if relay["format"] == "jpeg" else len(payload),
                "runner_ready_to_relay_ready_ms": elapsed(runner_ready, ready, "prepare working view"),
                "relay_ready_to_next_map_start_ms": elapsed(ready, next_map, "working view to next map"),
            }
            if reproduced:
                relay_metrics["jpeg_reproduced"] = True
    if recovered:
        relay_metrics["retained_pngs"] = recovered
    return {
        **relay_metrics,
        **metrics,
        "frame_received_to_artifacts_ready_ms": elapsed(frame, artifacts_ready, "frame to artifacts ready"),
        "artifacts_ready_to_runner_ready_ms": elapsed(artifacts_ready, runner_ready, "artifacts to runner ready"),
        "runner_ready_to_next_map_start_ms": elapsed(runner_ready, next_map, "runner ready to next map"),
        "next_map_start_to_dispatch_ms": elapsed(next_map, next_dispatch, "next map to dispatch"),
        "preview_geometry": geometry,
        "viewer": None if viewer is None else viewer_timing(
            viewer, first, original_preview, geometry, runner_ready, next_map, jpeg_path, ready),
    }


def expired_map_time(step: Path) -> int | None:
    """Recognize only a documented stale mapping refused before any input."""
    if step.name.partition("-")[0] not in ("click", "move", "drag", "scroll") or (step / "capture.json").exists():
        return None
    # No other artifacts, especially an input, follow-up frame or partial file.
    files = {path.name: path for path in step.iterdir()}
    expected = {"runner.json", "map.json", "map.exit", "map.stderr"}
    if set(files) != expected or any(p.is_symlink() or not p.is_file() for p in files.values()):
        return None
    runner = load(files["runner.json"])
    mapping = load(files["map.json"])
    for record in (runner, mapping):
        if (record.get("ok") is not False or record.get("issue") != "stale_observation"
                or record.get("stage") != "map_observation" or record.get("effect") != "none"
                or record.get("reason") != "observation-expired"
                or record.get("input_sent", False) is not False
                or any(k in record for k in ("capture_receipt", "dispatch_monotonic_ns", "dispatch_at",
                                             "input_dispatch_monotonic_ns", "input_delivery"))):
            return None
    receipt = runner.get("receipt")
    if (runner.get("delivery") != "not dispatched" or not isinstance(receipt, str)
            or reference(step, receipt) != files["map.json"]):
        return None
    cli, timing = runner.get("map_cli"), runner.get("map_cli_timing")
    if not isinstance(cli, dict) or not isinstance(timing, dict):
        return None
    code = cli.get("exit_code")
    if type(code) is not int or code <= 0 or files["map.exit"].stat().st_size > 16:
        return None
    if _read(files["map.exit"], 16).strip() != str(code).encode():
        return None
    start = timing.get("cli_started_monotonic_ns")
    end = timing.get("cli_returned_monotonic_ns")
    if type(start) is int and type(end) is int and 0 < start <= end:
        return end
    return None


def _refused_step_time(step: Path) -> int | None:
    """Recognize a frame or bound input refused before any desktop effect."""
    kind = step.name.partition("-")[0]
    if (step / "capture.json").exists():
        return None
    files = {path.name: path for path in step.iterdir()}
    if "runner.json" not in files or any(p.is_symlink() or not p.is_file() for p in files.values()):
        return None
    runner = load(files["runner.json"])
    if (runner.get("ok") is not False or runner.get("effect") != "none"
            or runner.get("capture_receipt") is not None or runner.get("preview") is not None):
        return None
    if kind == "frame":
        if runner.get("issue") != "window_not_active":
            return None
        if "windows.json" in files and "frame.json" not in files:
            pass
        elif "frame.json" in files and "windows.json" not in files:
            packet = load(files["frame.json"])
            if packet.get("ok") is not False or packet.get("issue") != "window_not_active" or "output" in packet:
                return None
        else:
            return None
        timing = runner.get("controller_timing")
    else:
        if "input.json" not in files:
            return None
        packet = load(files["input.json"])
        if not (runner.get("delivery") == packet.get("input_delivery") == "not-sent"
                and packet.get("ok") is False and "observation" not in packet):
            return None
        timing = runner.get("controller_timing")
    if not isinstance(timing, dict):
        return None
    start = timing.get("cli_started_monotonic_ns")
    end = timing.get("cli_returned_monotonic_ns")
    if type(start) is int and type(end) is int and 0 < start <= end:
        return end
    return None


def _viewless_input_time(step: Path) -> tuple[int, str] | None:
    """Recognize a completed input without a follow-up image (exit observation or closed window)."""
    if (step / "capture.json").exists():
        return None
    files = {path.name: path for path in step.iterdir()}
    if not {"runner.json", "input.json"} <= files.keys() or any(p.is_symlink() or not p.is_file() for p in files.values()):
        return None
    runner, packet = load(files["runner.json"]), load(files["input.json"])
    if (runner.get("delivery") != "completed" or packet.get("input_delivery") != "completed"
            or runner.get("capture_receipt") is not None or runner.get("preview") is not None
            or "observation" in packet):
        return None
    completed = packet.get("input_completed_monotonic_ns")
    if type(completed) is not int or completed <= 0:
        return None
    if isinstance(packet.get("task_observation"), dict) or isinstance(packet.get("process_observation"), dict):
        return completed, "exit_observed"
    failure = packet.get("observation_failure")
    if (runner.get("ok") is False and packet.get("ok") is False
            and runner.get("stage") == packet.get("stage") == "post_input_observation"
            and runner.get("reason") == packet.get("reason") == "observation-failed"
            and isinstance(failure, dict) and failure.get("ok") is False and "output" not in failure):
        return completed, "viewless"
    return None


def session_pairs(directory):
    """Order native frames and pre-dispatch refusals by monotonic time."""
    if not directory.is_dir() or directory != directory.resolve():
        raise _Invalid("--session requires the directory containing native steps")
    steps = {}
    observations = set()
    expired = []
    refused = []
    viewless = []
    exit_observed = []
    pointers = 0
    for step in directory.iterdir():
        kind, _, suffix = step.name.partition("-")
        pointer = kind in ("click", "move", "drag")
        if not suffix or not (pointer or kind in ("key", "keycode", "text", "scroll", "frame", "pad")):
            continue
        if step.is_symlink():
            raise _Invalid("Expected local step directories")
        if not step.is_dir():
            continue
        if len(steps) >= _MAX_STEPS or not re.fullmatch(r"[a-z]+-[A-Za-z0-9_.-]{1,100}", step.name):
            raise _Invalid("Too many steps or unsafe step name")
        try:
            path = step / "runner.json"
            refusal = expired_map_time(step)
            if refusal is not None:
                if refusal in steps:
                    raise _Invalid("Duplicate step time")
                steps[refusal] = (step.name, None, None)
                expired.append((refusal, step.name))
                continue
            refused_at = _refused_step_time(step)
            if refused_at is not None:
                if refused_at in steps:
                    raise _Invalid("Duplicate step time")
                steps[refused_at] = (step.name, None, None)
                refused.append((refused_at, step.name))
                continue
            viewless_info = _viewless_input_time(step)
            if viewless_info is not None:
                completed_at, category = viewless_info
                if completed_at in steps:
                    raise _Invalid("Duplicate step time")
                steps[completed_at] = (step.name, None, None)
                (exit_observed if category == "exit_observed" else viewless).append((completed_at, step.name))
                continue
            source = None
            if pointer:
                runner, original, _ = paired_input(path)
                for key, filename in (("map", "map.json"), ("receipt", "input.json")):
                    sibling = step / filename
                    if reference(step, runner[key]) != sibling:
                        raise _Invalid(f"Expected the runner's sibling {filename}")
                source = original["observation_id"]
                pointers += 1
            else:
                runner = load(path)
                if kind != "frame" and runner.get("delivery") != "completed":
                    raise _Invalid("Incomplete non-pointer action")
            cap = step / "capture.json"
            if reference(step, runner["capture_receipt"]) != cap:
                raise _Invalid("Expected the runner's sibling capture receipt")
            capture = load(cap)
            stamp = capture["frame_received_monotonic_ns"]
            elapsed(stamp, stamp, "frame receipt")
            observation = capture["observation_id"]
            if (runner.get("ok") is not True or capture.get("ok") is not True
                    or runner["frame_received_monotonic_ns"] != stamp
                    or not isinstance(observation, str) or not observation):
                raise _Invalid("Incomplete step or inconsistent capture time")
            if pointer:
                _followup(original, capture)
            if stamp in steps or observation in observations:
                raise _Invalid("Duplicate frame time or observation ID")
            steps[stamp] = (step.name, observation, source)
            observations.add(observation)
        except _Invalid as exc:
            raise _Invalid(f"Step {step.name}: {exc}") from exc
        except (KeyError, OSError, TypeError, ValueError, AttributeError) as exc:
            raise _Invalid(f"Step {step.name}: missing or invalid receipt") from exc
    if not steps:
        raise _Invalid("No native steps found directly under the session directory")

    samples, breaks = [], []
    ordered = [steps[t] for t in sorted(steps)]
    for (first, observation, source), (following, _, next_source) in zip(ordered, ordered[1:]):
        if source is None or next_source is None:
            continue  # A frame, key, keycode, text, scroll or pad observation separates pointer sequences.
        label = f"{first} -> {following}"
        if observation != next_source:
            breaks.append(label)
            continue
        samples.append({"id": label, "first": f"{first}/runner.json", "next": f"{following}/runner.json"})
    summary = {"steps": len(steps), "pointer_steps": pointers,
               "linked_pairs": len(samples), "unlinked_neighbors": breaks}
    if expired:
        summary["expired_maps"] = [name for _, name in sorted(expired)]
    if refused:
        summary["refused_steps"] = [name for _, name in sorted(refused)]
    if viewless:
        summary["viewless_inputs"] = [name for _, name in sorted(viewless)]
    if exit_observed:
        summary["exit_observed_inputs"] = [name for _, name in sorted(exit_observed)]
    return samples, summary


def _sample(parent, sample, retained, recheck):
    if set(sample) == {"id", "first_input", "next_input"}:
        return _native_pair(reference(parent, sample["first_input"]), reference(parent, sample["next_input"]), retained)
    if set(sample) - {"id", "first", "next", "viewer"}:
        raise _Invalid("Unknown sample fields")
    viewer = sample.get("viewer")
    return audit_pair(reference(parent, sample["first"]), reference(parent, sample["next"]),
                      None if viewer is None else reference(parent, viewer),
                      recheck_pruned=recheck, use_retained=retained)


def timing(source, *, session=False, use_retained=False, recheck_pruned=False):
    """Validate a closed session or a private selection. Never contact the desktop."""
    result = {"clock_basis": "caller-declared same boot and monotonic clock", "scope": _SCOPE}
    number = None
    try:
        validate_filesystem_path(source)
        path = Path(source).absolute()
        if session:
            samples, result["session"] = session_pairs(path)
            parent = path
        else:
            raw = _read(path, 1024 * 1024)
            result["index_sha256"] = hashlib.sha256(raw).hexdigest()
            samples = parse_json(raw)["samples"]
            if not isinstance(samples, list) or not 1 <= len(samples) <= _MAX_STEPS:
                raise _Invalid("Expected 1–4096 linked samples")
            parent = path.parent
        audited = {}
        for number, sample in enumerate(samples, 1):
            label = sample["id"]
            if not session and (not isinstance(label, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", label)):
                raise _Invalid("Expected a short sample ID")
            if label in audited:
                raise _Invalid("Duplicate sample ID")
            audited[label] = _sample(parent, sample, use_retained, recheck_pruned)
        return success(**result, samples=audited)
    except (AttributeError, KeyError, OSError, RuntimeError, TypeError, ValueError, OverflowError) as exc:
        message = str(exc) if isinstance(exc, _Invalid) else "Missing, unsafe or invalid timing evidence"
        if number is not None:
            message = f"Sample {number}: {message}"
        return failure("invalid_input", message, stage="verify_timing", effect="none")

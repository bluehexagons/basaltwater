"""Build and optionally verify and render a private Kdenlive rough cut on Linux."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import subprocess
import tempfile

from lib.atomic_io import write_json_atomic
from lib.edit_plan import collect, command, load_plan, probe
from lib.edit_titles import title_holds
from lib.kdenlive_project import project
from lib.media_measurements import parse_analysis
from lib.streamed_process import run_captured
from lib.tool_results import add_json_option, artifact, exception_issue, failure, success, write_result
from lib.validation import validate_filesystem_path


# The MLT consumer takes a numeric matrix (709), while transfer and
# primaries take FFmpeg names. A textual matrix can silently produce GBR.
_DELIVERY = """<profiles version="1">
 <profile name="Delivery 1080p60" category="Custom" extension="mp4"
  args="f=mp4 movflags=+faststart vcodec=libx264 pix_fmt=yuv420p preset=fast vb=20M g=30 bf=2
   color_primaries=bt709 color_trc=bt709 colorspace=709 acodec=aac ab=384k ar=48000 channels=2"/>
</profiles>"""


def _editor(folder: Path, render: bool, delivery: bool, *, mix_only: bool = False) -> None:
    with tempfile.TemporaryDirectory(prefix="edit-") as home:
        env = dict(os.environ, HOME=home, TMPDIR=home, XDG_CONFIG_HOME=f"{home}/config",
                   XDG_DATA_HOME=f"{home}/data", XDG_STATE_HOME=f"{home}/state",
                   XDG_CACHE_HOME=f"{home}/cache", QT_QPA_PLATFORM="offscreen")
        kde = ["kdenlive", "--config", f"{home}/kdenliverc", "--no-welcome"]
        path = str(folder / "draft.kdenlive")
        command([*kde, "--verify-file", path], env=env, timeout=90)
        if mix_only:
            # Let MLT perform all the trims and mixing. Keep the consumer
            # resource relative so MLT never parses the user's output path.
            command(["melt", "-silent", path, "-consumer", "avformat:mix.m4a", "f=mp4",
                     "acodec=aac", "ab=384k", "ar=48000", "channels=2", "vn=1", "video_off=1", "real_time=-1"],
                    cwd=str(folder), env=env, timeout=900, max_bytes=2 * 1024**2)
        elif render:
            preset, target = "MP4-H264/AAC", "preview.mp4"
            if delivery:
                preset, target = "Delivery 1080p60", "delivery.mp4"
                profiles = Path(env["XDG_DATA_HOME"]) / "kdenlive/export"
                profiles.mkdir(parents=True, exist_ok=True)
                (profiles / "customprofiles.xml").write_text(_DELIVERY, encoding="utf-8")
            command([*kde, "--render", "--render-preset", preset, path, str(folder / target)],
                    env=env, timeout=900, max_bytes=2 * 1024**2)


def _review_frames(plan: dict) -> list[int]:
    positions = {marker["frame"] for marker in plan["markers"]}
    for track in plan["tracks"]:
        if track["kind"] == "video":
            for clip in track["clips"]:
                start, length = clip["at"], clip["frames"]
                positions.update((start, start + length // 2, start + length - 1))
                for effect in ("transform", "crop"):
                    positions.update(start + key[0] for key in clip.get(effect, ()))
    return sorted(positions)


def _selection(samples: list[int]) -> str:
    # A flat sum builds a left-deep tree. FFmpeg can fail with ENOMEM
    # above 100 terms even for a short timeline with many markers.
    terms = [f"eq(n,{n})" for n in samples]
    while len(terms) > 1:
        terms = ["(" + "+".join(terms[i:i+8]) + ")" for i in range(0, len(terms), 8)]
    return terms[0]


def _holds(path: Path, fps: int, frames: int) -> list[dict]:
    """Flag near-static runs, including one still in progress at EOF."""
    raw = command(["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-i", str(path), "-an",
                   "-vf", "scale=320:180,freezedetect=n=-55dB:d=0.1,metadata=mode=print:file=-",
                   "-f", "null", "-"], timeout=300, max_bytes=4 * 1024**2)
    holds = []
    for line in raw.splitlines():
        key, _, value = line.partition("=")
        if key == "lavfi.freezedetect.freeze_start":
            start = round(float(value) * fps)
            holds.append({"frame": start, "frames": frames - start})
        elif key == "lavfi.freezedetect.freeze_end" and holds:
            holds[-1]["frames"] = round(float(value) * fps) - holds[-1]["frame"]
    return holds


def _mix(path: Path, duration: float) -> dict:
    """Measure the decoded mix, including encoder overshoots and the tail."""
    filters = "astats=metadata=0:reset=0,ebur128=peak=true:framelog=verbose,silencedetect=n=-50dB:d=0.25"
    result = run_captured(["ffmpeg", "-nostdin", "-hide_banner", "-nostats", "-xerror", "-i", str(path),
                           "-map", "0:a:0", "-af", filters, "-f", "null", "-"],
                          timeout=300, max_bytes=2 * 1024**2)
    if result.returncode:
        raise RuntimeError(f"Audio review failed: {result.stderr[-600:]}")
    levels = parse_analysis(result.stderr, duration)
    # Complete silence has a non-finite peak, represented by JSON null.
    if levels["integrated_lufs"] is None or "sample_peak_dbfs" not in levels["overall"]:
        raise RuntimeError("Audio review missing FFmpeg measurements")
    return levels


def _check_delivery(streams: dict, *, mix_only: bool = False) -> None:
    expected = {"audio": {"codec_name": "aac", "profile": "LC", "sample_rate": "48000", "channels": 2}}
    if not mix_only:
        expected["video"] = {"codec_name": "h264", "profile": "High", "pix_fmt": "yuv420p", "color_range": "tv",
                             "color_space": "bt709", "color_transfer": "bt709", "color_primaries": "bt709",
                             "field_order": "progressive"}
    elif "video" in streams:
        raise RuntimeError("Unexpected video in audio export")
    for kind, fields in expected.items():
        for key, value in fields.items():
            actual = streams.get(kind, {}).get(key)
            if actual != value:
                raise RuntimeError(f"Delivery {kind} expected {key}={value}, got {actual}")


def _review(folder: Path, plan: dict, frames: int, delivery: bool, *, mix_only: bool = False) -> list:
    name = "delivery" if delivery else "preview"
    path = folder / ("mix.m4a" if mix_only else f"{name}.mp4")
    streams = probe(path, plan["fps"], decode=True)
    video = streams.get("video", {})
    if not mix_only and (video.get("frames") != frames or video.get("height") != plan["height"]
                         or video.get("width") != plan["height"] * 16 // 9):
        raise RuntimeError("Rendered video frame count or size differs from plan")
    if any(t["kind"] == "audio" for t in plan["tracks"]):
        if abs(streams.get("audio", {}).get("frames", -100) - frames) > 3:
            raise RuntimeError("Missing audio or audio duration differs by more than three frames")
    if delivery or mix_only:
        _check_delivery(streams, mix_only=mix_only)
    mix = _mix(path, frames / plan["fps"]) if "audio" in streams else None
    report = {"streams": streams, "mix": mix, "markers": plan["markers"]}
    if titles := title_holds(plan):
        report["title_holds"] = titles
    if mix_only:
        write_json_atomic(str(folder / "review.json"), report)
        return [artifact("mix", path, "audio/mp4"), artifact("review", folder / "review.json", "application/json")]
    holds = _holds(path, plan["fps"], frames)
    samples = _review_frames(plan)
    filters = f"select='{_selection(samples)}',scale=320:180,tile=3x6"
    # Dense edits can exceed Linux's per-argument byte limit. Give FFmpeg
    # the graph as a file in that case, keeping short reviews compatible
    # with older versions that lack the -/option syntax.
    with tempfile.TemporaryDirectory(prefix="edit-review-") as tmp:
        graph = ["-vf", filters]
        if len(filters) > 64 * 1024:
            script = Path(tmp) / "review.txt"
            script.write_text(filters, encoding="ascii")
            graph = ["-/filter:v", str(script)]
        command(["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-n", "-i", str(path), "-an",
                 *graph, "-fps_mode", "passthrough", str(folder / "cuts-%02d.png")], timeout=300)
    sheets = [folder / f"cuts-{i + 1:02d}.png" for i in range((len(samples) + 17) // 18)]
    if not all(sheet.is_file() for sheet in sheets):
        raise RuntimeError("Incomplete cut review")
    write_json_atomic(str(folder / "review.json"), {**report, "holds": holds, "sheets": [
        {"path": sheet.name, "frames": samples[i*18:i*18+18]} for i, sheet in enumerate(sheets)]})
    return [artifact(name, path, "video/mp4"), artifact("review", folder / "review.json", "application/json"),
            *(artifact("cut_sheet", sheet, "image/png") for sheet in sheets)]


def build(source: str, output: str, *, verify: bool = False, render: bool = False, delivery: bool = False,
          mix_only: bool = False) -> dict:
    stage, effect = "plan", "none"
    artifacts = []
    try:
        validate_filesystem_path(source, must_exist=True)
        validate_filesystem_path(output)
        path, folder = Path(source).absolute(), Path(output).absolute()
        plan = load_plan(path)
        if mix_only and (render or delivery or not any(t["kind"] == "audio" for t in plan["tracks"])):
            raise ValueError("Mix requires an audio track and no video export")
        if delivery:
            if plan["height"] != 1080 or plan["fps"] != 60 or not any(t["kind"] == "audio" for t in plan["tracks"]):
                raise ValueError("Delivery requires a 1080p60 project with audio")
            render = True
        frames = max(c["at"] + c["frames"] for t in plan["tracks"] for c in t["clips"])
        stage = "media"
        folder.mkdir(mode=0o700)
        effect = "partial"
        media = collect(plan, path.parent, folder)
        stage = "project"
        # Kdenlive 26.12 --verify-file counts embedded guide snaps as inconsistencies.
        # Preserve them in its native marker import format.
        markers = [{"pos": m["frame"], "comment": m["label"], "type": 0, "duration": 0}
                   for m in plan["markers"]]
        write_json_atomic(str(folder / "markers.json"), markers)
        write_json_atomic(str(folder / "edit.json"), plan)
        (folder / "draft.kdenlive").write_bytes(project(plan, media))
        artifacts = [artifact("kdenlive_project", folder / "draft.kdenlive", "application/xml"),
                     artifact("edit_plan", folder / "edit.json", "application/json"),
                     artifact("timeline_markers", folder / "markers.json", "application/json")]
        verified = verify or render or mix_only
        if verified:
            stage = "editor"
            _editor(folder, render, delivery, mix_only=mix_only)
        if render or mix_only:
            stage = "review"
            artifacts.extend(_review(folder, plan, frames, delivery, mix_only=mix_only))
        return success(artifacts=artifacts, frames=frames, fps=plan["fps"], verified=verified,
                       rendered=render, delivery=delivery, mix_only=mix_only,
                       tracks=len(plan["tracks"]), sources=len(media))
    except (ValueError, OSError, RuntimeError, subprocess.SubprocessError, RecursionError) as exc:
        issue = "wait_timeout" if isinstance(exc, subprocess.TimeoutExpired) else exception_issue(exc)
        return failure(issue, str(exc), stage=stage, effect=effect, artifacts=artifacts)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("plan", metavar="PLAN.json", help="Trusted UTF-8 edit list, media paths relative to the plan")
    parser.add_argument("--output", required=True, metavar="NEW_DIRECTORY", help="New project and copied media")
    parser.add_argument("--verify", action="store_true", help="Run Kdenlive's headless consistency check")
    exports = parser.add_mutually_exclusive_group()
    exports.add_argument("--render", action="store_true", help="Verify, render and sample the cuts")
    exports.add_argument("--delivery", action="store_true", help="Verify and export a 1080p60 Rec.709 H.264/AAC MP4")
    exports.add_argument("--mix-only", action="store_true", help="Verify and review the timeline as stereo 48 kHz AAC")
    add_json_option(parser, default=True)
    args = parser.parse_args()
    return write_result(build(args.plan, args.output, verify=args.verify, render=args.render, delivery=args.delivery,
                              mix_only=args.mix_only))


if __name__ == "__main__":
    raise SystemExit(main())

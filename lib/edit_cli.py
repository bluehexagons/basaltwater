"""Build and optionally verify and render a private Kdenlive rough cut on Linux."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import subprocess
import tempfile

from lib.atomic_io import write_json_atomic
from lib.edit_plan import collect, command, load_plan, probe
from lib.kdenlive_project import project
from lib.tool_results import add_json_option, artifact, exception_issue, failure, success, write_result
from lib.validation import validate_filesystem_path


def _editor(folder: Path, render: bool) -> None:
    with tempfile.TemporaryDirectory(prefix="edit-") as home:
        env = dict(os.environ, HOME=home, TMPDIR=home, XDG_CONFIG_HOME=f"{home}/config",
                   XDG_DATA_HOME=f"{home}/data", XDG_STATE_HOME=f"{home}/state",
                   XDG_CACHE_HOME=f"{home}/cache", QT_QPA_PLATFORM="offscreen")
        kde = ["kdenlive", "--config", f"{home}/kdenliverc", "--no-welcome"]
        path = str(folder / "draft.kdenlive")
        command([*kde, "--verify-file", path], env=env, timeout=90)
        if render:
            command([*kde, "--render", "--render-preset", "MP4-H264/AAC", path, str(folder / "preview.mp4")],
                    env=env, timeout=900, max_bytes=2 * 1024**2)


def _review_frames(plan: dict) -> list[int]:
    positions = {marker["frame"] for marker in plan["markers"]}
    for track in plan["tracks"]:
        if track["kind"] == "video":
            for clip in track["clips"]:
                start, length = clip["at"], clip["frames"]
                positions.update((start, start + length // 2, start + length - 1))
    return sorted(positions)


def _review(folder: Path, plan: dict, frames: int) -> list:
    path = folder / "preview.mp4"
    streams = probe(path, plan["fps"], decode=True)
    video = streams.get("video", {})
    if (video.get("frames") != frames or video.get("height") != plan["height"]
            or video.get("width") != plan["height"] * 16 // 9):
        raise RuntimeError("Rendered video frame count or size differs from plan")
    if any(t["kind"] == "audio" for t in plan["tracks"]):
        if abs(streams.get("audio", {}).get("frames", -100) - frames) > 3:
            raise RuntimeError("Missing audio or audio duration differs by more than three frames")
    samples = _review_frames(plan)
    select = "+".join(f"eq(n,{n})" for n in samples)
    command(["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-n", "-i", str(path), "-an",
             "-vf", f"select='{select}',scale=320:180,tile=3x6", "-fps_mode", "passthrough",
             str(folder / "cuts-%02d.png")], timeout=300)
    sheets = [folder / f"cuts-{i + 1:02d}.png" for i in range((len(samples) + 17) // 18)]
    if not all(sheet.is_file() for sheet in sheets):
        raise RuntimeError("Incomplete cut review")
    write_json_atomic(str(folder / "review.json"), {"streams": streams, "markers": plan["markers"], "sheets": [
        {"path": sheet.name, "frames": samples[i*18:i*18+18]} for i, sheet in enumerate(sheets)]})
    return [artifact("preview", path, "video/mp4"), artifact("review", folder / "review.json", "application/json"),
            *(artifact("cut_sheet", sheet, "image/png") for sheet in sheets)]


def build(source: str, output: str, *, verify: bool = False, render: bool = False) -> dict:
    stage, effect = "plan", "none"
    artifacts = []
    try:
        validate_filesystem_path(source, must_exist=True)
        validate_filesystem_path(output)
        path, folder = Path(source).absolute(), Path(output).absolute()
        plan = load_plan(path)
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
        if verify or render:
            stage = "editor"
            _editor(folder, render)
        if render:
            stage = "review"
            artifacts.extend(_review(folder, plan, frames))
        return success(artifacts=artifacts, frames=frames, fps=plan["fps"], verified=verify or render,
                       rendered=render, tracks=len(plan["tracks"]), sources=len(media))
    except (ValueError, OSError, RuntimeError, subprocess.SubprocessError, RecursionError) as exc:
        issue = "wait_timeout" if isinstance(exc, subprocess.TimeoutExpired) else exception_issue(exc)
        return failure(issue, str(exc), stage=stage, effect=effect, artifacts=artifacts)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("plan", metavar="PLAN.json", help="Trusted UTF-8 edit list, media paths relative to the plan")
    parser.add_argument("--output", required=True, metavar="NEW_DIRECTORY", help="New project and copied media")
    parser.add_argument("--verify", action="store_true", help="Run Kdenlive's headless consistency check")
    parser.add_argument("--render", action="store_true", help="Verify, render and sample the cuts")
    add_json_option(parser, default=True)
    args = parser.parse_args()
    return write_result(build(args.plan, args.output, verify=args.verify, render=args.render))


if __name__ == "__main__":
    raise SystemExit(main())

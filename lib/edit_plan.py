"""Versioned edit decisions for trusted local footage. All offsets are frames."""

from __future__ import annotations

from fractions import Fraction
import json
import os
from pathlib import Path
import re
import stat

from lib.media_cli import demuxer, snapshot
from lib.streamed_process import run_captured
from lib.validation import validate_filesystem_path, validate_no_control_characters


def _unique(pairs: list) -> dict:
    value = dict(pairs)
    if len(pairs) != len(value):
        raise ValueError("Duplicate JSON key")
    return value


def _fields(obj: dict, required: set, optional: tuple = ()) -> None:
    if not isinstance(obj, dict) or not required <= obj.keys() or obj.keys() - required - set(optional):
        raise ValueError(f"Expected fields {sorted(required)}, optional {list(optional)}")


def _number(value: int, minimum: int = 0) -> int:
    if type(value) is not int or not minimum <= value <= 2**31 - 1:
        raise ValueError(f"Expected integer >= {minimum}")
    return value


def _text(value: str, limit: int = 128) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ValueError(f"Expected 1–{limit} characters")
    value.encode("utf-8")
    validate_no_control_characters(value, "Edit text")
    if "\ufffe" in value or "\uffff" in value:
        raise ValueError("Invalid XML character")
    return value


def _rectangles(clip: dict, kind: str, height: int) -> None:
    width = height * 16 // 9
    for effect in ("transform", "crop"):
        if effect not in clip:
            continue
        keys = clip[effect]
        if kind != "video" or not isinstance(keys, list) or not 1 <= len(keys) <= 64:
            raise ValueError(f"Expected 1–64 {effect} keys on a video clip")
        previous = -1
        for key in keys:
            lengths = (5, 6) if effect == "transform" else (5,)
            if not isinstance(key, list) or len(key) not in lengths or any(type(v) is not int for v in key):
                raise ValueError(f"Expected {effect} rectangle with integer keys")
            frame, x, y, w, h = key[:5]
            if len(key) == 6 and not 0 <= key[5] <= 100:
                raise ValueError("Expected transform opacity from 0 to 100 percent")
            if not previous < frame < clip["frames"] or (previous < 0 and frame != 0):
                raise ValueError(f"Expected increasing {effect} frames from zero within the clip")
            previous = frame
            if effect == "crop":
                if not (0 <= x < x + w <= width and 0 <= y < y + h <= height):
                    raise ValueError("Crop must fit inside the canvas")
            elif not (0 < w <= 4 * width and 0 < h <= 4 * height
                      and abs(x) <= 4 * width and abs(y) <= 4 * height and w * 9 == h * 16):
                raise ValueError("Expected a 16:9 transform within four canvas widths and heights")


def load_plan(path: Path) -> dict:
    plan = json.loads(snapshot(str(path), 1024 * 1024).decode("utf-8"), object_pairs_hook=_unique)
    _fields(plan, {"version", "height", "fps", "tracks"}, ("markers",))
    if (_number(plan["version"]) != 1 or _number(plan["height"]) not in (720, 1080)
            or _number(plan["fps"]) not in (24, 25, 30, 50, 60)):
        raise ValueError("Expected edit version 1, 720/1080p, 24/25/30/50/60 fps")
    if not isinstance(plan["tracks"], list) or not 1 <= len(plan["tracks"]) <= 16:
        raise ValueError("Expected 1–16 tracks")
    video_end = end = count = key_count = 0
    for track in plan["tracks"]:
        _fields(track, {"name", "kind", "clips"})
        _text(track["name"])
        if track["kind"] not in ("video", "audio") or not isinstance(track["clips"], list) or not track["clips"]:
            raise ValueError("Expected video or audio track with clips")
        position = 0
        for clip in track["clips"]:
            if isinstance(clip, dict) and "title" in clip:
                _fields(clip, {"title", "frames"}, ("at", "transform", "crop"))
                title = clip["title"]
                _fields(title, {"text", "x", "y", "size"}, ("color", "bold", "font"))
                _text(title["text"])
                if "font" in title:
                    _text(title["font"])
                if type(title.get("bold", False)) is not bool:
                    raise ValueError("Expected a boolean for title bold")
                if (track["kind"] != "video" or _number(title["size"], 1) > plan["height"]
                        or _number(title["x"]) >= plan["height"] * 16 // 9
                        or _number(title["y"]) >= plan["height"]
                        or not re.fullmatch(r"#[0-9a-fA-F]{6}", _text(title.get("color", "#ffffff")))):
                    raise ValueError("Expected a video title with on-canvas origin, valid size and #rrggbb color")
            else:
                _fields(clip, {"source", "frames"}, ("in", "at", "name", "transform", "crop", "blur"))
                if "blur" in clip and (track["kind"] != "video" or _number(clip["blur"], 1) > 100):
                    raise ValueError("Expected video blur from 1 to 100 pixels")
                _text(clip["source"], 4096)
                if "name" in clip:
                    _text(clip["name"], 255)
                _number(clip.setdefault("in", 0))
            position = _number(clip.setdefault("at", position), position) + _number(clip["frames"], 1)
            _rectangles(clip, track["kind"], plan["height"])
            key_count += len(clip.get("transform", ())) + len(clip.get("crop", ()))
            if key_count > 1024:
                raise ValueError("Expected at most 1024 total transform and crop keys")
            count += 1
        end = max(end, position)
        if track["kind"] == "video":
            video_end = max(video_end, position)
    if end != video_end or end > plan["fps"] * 600 or count > 256:
        raise ValueError("Expected video through the end, at most 600 seconds and 256 total cuts")
    markers = plan.setdefault("markers", [])
    if not isinstance(markers, list) or len(markers) > 1024:
        raise ValueError("Expected up to 1024 markers")
    positions = set()
    for marker in markers:
        _fields(marker, {"frame", "label"})
        _text(marker["label"])
        if _number(marker["frame"]) >= end or marker["frame"] in positions:
            raise ValueError("Marker outside timeline or duplicate position")
        positions.add(marker["frame"])
    return plan


def command(args: list[str], **options) -> str:
    result = run_captured(args, **options)
    if result.returncode:
        action = next((f" {arg}" for arg in args if arg in ("--verify-file", "--render")), "")
        raise RuntimeError(f"{args[0]}{action} exited {result.returncode}: {result.stderr[-600:]}")
    return result.stdout


def _check_timing(path: Path, fps: int, time_base: Fraction, frames: int) -> None:
    # MP4's B-frames can be stored out of presentation order. Each timestamp
    # must land on the nearest container tick to the zero-based frame grid.
    raw = command(["ffprobe", "-v", "error", "-protocol_whitelist", "file", "-select_streams", "v:0",
                   "-show_entries", "packet=pts,duration", "-of", "csv=p=0", str(path)],
                  timeout=120, max_bytes=16 * 1024**2)
    try:
        packets = sorted(tuple(map(int, row.split(",")[:2])) for row in raw.splitlines() if row)
    except ValueError as exc:
        raise ValueError(f"Missing video timestamps or durations in {path.name}") from exc
    step, scale = fps * time_base.numerator, time_base.denominator
    if not 0 < step <= scale or len(packets) != frames or frames <= 0:
        raise ValueError(f"Invalid time base or video packet count in {path.name}, expected {frames} frames")
    previous = -1
    for index, (pts, duration) in enumerate(packets):
        if (pts <= previous or 2 * abs(pts * step - index * scale) > step
                or duration <= 0 or abs(duration * step - scale) >= step):
            raise ValueError(f"Expected constant {fps} fps in {path.name} at frame {index}, "
                             f"got pts={pts} duration={duration} in {time_base}")
        previous = pts


def probe(path: Path, fps: int, *, decode: bool = False) -> dict:
    raw = command(["ffprobe", "-v", "error", "-protocol_whitelist", "file",
                   *(["-count_frames"] if decode else []), "-show_entries",
                   "stream=codec_type,width,height,avg_frame_rate,r_frame_rate,duration_ts,time_base,nb_read_frames,"
                   "codec_name,profile,pix_fmt,color_range,color_space,color_transfer,color_primaries,field_order,"
                   "sample_rate,channels,bit_rate",
                   "-of", "json", str(path)], timeout=300 if decode else 30)
    streams = {}
    for stream in json.loads(raw).get("streams", []):
        kind = stream["codec_type"]
        if kind not in ("video", "audio") or kind in streams:
            raise ValueError(f"Expected at most one video and audio stream in {path.name}")
        try:
            duration = int(stream["duration_ts"]) * Fraction(stream["time_base"]) * fps
            if kind == "video":
                if Fraction(stream["avg_frame_rate"]) != fps or Fraction(stream["r_frame_rate"]) != fps:
                    raise ValueError
                # MP4 edit lists can round the stream end to milliseconds.
                # Confirm the nearest count against every packet below.
                frames = int(stream["nb_read_frames"]) if decode else round(duration)
            else:
                frames = int(duration)  # Only complete audio frames are available for a trim.
        except (KeyError, ValueError, ZeroDivisionError) as exc:
            raise ValueError(f"Expected known duration and project video rate in {path.name}") from exc
        if kind == "video":
            _check_timing(path, fps, Fraction(stream["time_base"]), frames)
        streams[kind] = dict(stream, frames=frames)
    return streams


def _copy(path: Path, target: Path, remaining: int) -> tuple[Path, int]:
    validate_filesystem_path(str(path), must_exist=True)
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as source:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or not 0 < before.st_size <= remaining:
            raise ValueError("Expected regular local media within 8 GiB total")
        header = source.read(16)
        container = "png" if header == b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" else demuxer(header)
        extension = {"mov": "mp4", "wav": "wav", "flac": "flac", "ogg": "ogg", "png": "png"}.get(container)
        if not extension:
            raise ValueError("Use stream-timed MP4, WAV, FLAC, Ogg or a PNG still")
        target = target.with_suffix("." + extension)
        with target.open("xb") as copy:
            source.seek(0)
            left = before.st_size
            while left:
                block = source.read(min(left, 1024**2))
                if not block:
                    raise ValueError("Short read while copying media")
                copy.write(block)
                left -= len(block)
        after = os.fstat(fd)
        if (after.st_size, after.st_ctime_ns) != (before.st_size, before.st_ctime_ns):
            raise ValueError("Media changed during copy")
    return target, before.st_size


def collect(plan: dict, base: Path, folder: Path) -> dict:
    """Copy once per original. Rewriting paths makes the cut list portable too."""
    media = {}
    originals = {}
    remaining = 8 * 1024**3
    folder.joinpath("media").mkdir()
    for track in plan["tracks"]:
        for clip in track["clips"]:
            if "title" in clip:
                continue
            path = base / clip["source"]
            if path not in originals:
                copied, size = _copy(path, folder / "media" / f"{len(media) + 1:03}", remaining)
                remaining -= size
                name = str(copied.relative_to(folder))
                if copied.suffix == ".png":
                    # Still clips have no packet clock. Decode the copied image once
                    # and give it enough duration for any cut on this timeline.
                    command(["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-abort_on", "empty_output",
                             "-protocol_whitelist", "file", "-max_pixels", "33554432", "-f", "png_pipe",
                             "-i", str(copied), "-frames:v", "1", "-f", "null", "-"], timeout=30)
                    streams = {"video": {"frames": plan["fps"] * 600}}
                else:
                    streams = probe(copied, plan["fps"])
                if not streams:
                    raise ValueError("No playable streams")
                originals[path] = name
                media[name] = {"id": 4 + len(media), "source": name, "name": _text(clip.get("name", path.name), 255),
                               "frames": streams.get("video", streams.get("audio"))["frames"], "streams": streams}
            clip["source"] = originals[path]
            item = media[clip["source"]]
            if clip.setdefault("name", item["name"]) != item["name"]:
                raise ValueError("Use one bin name per source")
            stream = item["streams"].get(track["kind"])
            if not stream or clip["in"] + clip["frames"] > min(stream["frames"], item["frames"]):
                raise ValueError(f"{path.name} lacks {track['kind']} through the requested out point")
    return media

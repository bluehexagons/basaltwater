"""A private, bounded derivative of an existing desktop capture."""

from __future__ import annotations

import hashlib
import io
import os
from pathlib import Path
import shutil
import stat
import struct
import subprocess
import time
import zlib

from desktop.evidence_media import media_command
from desktop.qa_artifacts import MAX_MEDIA_BYTES, file_digest, new_bundle
from lib.validation import validate_filesystem_path

MAX_WIDTH = 2048


def validate_width(width: int) -> None:
    if type(width) is not int or not 1 <= width <= MAX_WIDTH:
        raise ValueError(f"Preview width must be from 1 through {MAX_WIDTH} pixels")


def png_geometry(path: Path) -> list[int]:
    with path.open("rb") as stream:
        header = stream.read(24)
    return _png_header_geometry(header)


def _png_header_geometry(header: bytes) -> list[int]:
    if len(header) < 24 or header[:16] != b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR":
        raise ValueError("Expected a PNG with a standard IHDR header")
    return list(struct.unpack(">II", header[16:24]))


def _is_valid_standard_png(data: bytes, width: int, height: int) -> bool:
    """Verify a noninterlaced 8-bit RGB/RGBA PNG stream without re-encoding."""
    if len(data) < 33 or data[:8] != b"\x89PNG\r\n\x1a\n":
        return False
    pos, compressed, channels, ended, idat_ended = 8, bytearray(), 0, False, False
    view = memoryview(data)
    while pos < len(data):
        if pos + 12 > len(data):
            return False
        length = struct.unpack_from(">I", view, pos)[0]
        kind = data[pos + 4:pos + 8]
        end = pos + 12 + length
        if end > len(data):
            return False
        chunk = view[pos + 4:end - 4]
        if zlib.crc32(chunk) != struct.unpack_from(">I", view, end - 4)[0]:
            return False
        if not channels:
            if kind != b"IHDR" or length != 13:
                return False
            w, h, bits, color, compression, filtering, interlace = struct.unpack_from(">IIBBBBB", view, pos + 8)
            if (w, h) != (width, height) or bits != 8 or color not in (2, 6) or compression or filtering or interlace:
                return False
            channels = 3 if color == 2 else 4
        elif kind == b"IDAT":
            if idat_ended:
                return False
            compressed.extend(view[pos + 8:end - 4])
        elif kind == b"IEND":
            if length or end != len(data) or not compressed:
                return False
            ended = True
            break
        elif kind in (b"IHDR", b"acTL", b"tRNS") or not kind[0] & 32:
            return False
        elif compressed:
            idat_ended = True
        pos = end
    if not ended:
        return False
    stride = width * channels
    expected = (stride + 1) * height
    try:
        decoder = zlib.decompressobj()
        raw = decoder.decompress(compressed, expected + 1)
    except zlib.error:
        return False
    if len(raw) != expected or not decoder.eof or decoder.unused_data or decoder.unconsumed_tail:
        return False
    return max(raw[::stride + 1]) <= 4


def _read_source_png(source_path: str) -> tuple[bytes, str]:
    """Read and hash a bounded regular source PNG without copying it to disk."""
    validate_filesystem_path(source_path, must_exist=True)
    path = Path(source_path).absolute()
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode) or not 0 < before.st_size <= MAX_MEDIA_BYTES:
            raise ValueError("Evidence input must be a regular file of 1 byte to 128 MiB")
        data = stream.read(before.st_size + 1)
        after = os.fstat(stream.fileno())
    if (len(data) != before.st_size
            or (before.st_mtime_ns, before.st_ctime_ns) != (after.st_mtime_ns, after.st_ctime_ns)):
        raise ValueError("Evidence input changed while reading")
    return data, hashlib.sha256(data).hexdigest()


def _render_with_pillow(data: bytes, width: int, height: int, output: Path) -> str | None:
    """Fast in-process nearest-neighbor preview for standard 8-bit RGB/RGBA PNGs."""
    try:
        from PIL import Image
    except ImportError:
        return None
    previous_max = Image.MAX_IMAGE_PIXELS
    Image.MAX_IMAGE_PIXELS = 32 * 1024 * 1024
    try:
        with Image.open(io.BytesIO(data), formats=["PNG"]) as image:
            if (image.mode not in ("RGB", "RGBA") or "transparency" in image.info
                    or getattr(image, "is_animated", False)):
                return None
            resized = image.resize((width, height), resample=Image.Resampling.NEAREST)
            resized.info.clear()
            encoded = io.BytesIO()
            resized.save(encoded, format="PNG", compress_level=3)
            payload = encoded.getvalue()
    except (Image.DecompressionBombError, SyntaxError, OSError):
        return None
    finally:
        Image.MAX_IMAGE_PIXELS = previous_max
    if _png_header_geometry(payload[:24]) != [width, height]:
        raise ValueError("Preview PNG geometry does not match the requested size")
    with output.open("xb") as stream:
        os.fchmod(stream.fileno(), 0o600)
        stream.write(payload)
    return hashlib.sha256(payload).hexdigest()


def make_preview(capture: dict, width: int) -> dict:
    validate_width(width)
    folder = new_bundle()
    try:
        data, source_sha = _read_source_png(capture["output"])
        expected = capture.get("artifact_sha256")
        if expected is not None and source_sha != expected:
            raise ValueError("Capture no longer matches its receipt")
        image_width, image_height = _png_header_geometry(data[:24])
        if (not 0 < image_width <= 16384 or not 0 < image_height <= 16384
                or image_width * image_height > 32 * 1024 * 1024):
            raise ValueError("Source exceeds the 32-megapixel capture limit")
        if [image_width, image_height] != capture.get("image_geometry", capture.get("geometry")):
            raise ValueError("Capture PNG geometry does not match its receipt")
        width = min(width, image_width)
        height = max(1, width * image_height // image_width)
        output = folder / "preview.png"
        artifact_sha = None
        if (width, height) == (image_width, image_height) and _is_valid_standard_png(data, width, height):
            with output.open("xb") as stream:
                os.fchmod(stream.fileno(), 0o600)
                stream.write(data)
            artifact_sha = source_sha
        if artifact_sha is None:
            artifact_sha = _render_with_pillow(data, width, height, output)
        if artifact_sha is None:
            source = folder / "source.png"
            with source.open("xb") as stream:
                os.fchmod(stream.fileno(), 0o600)
                stream.write(data)
            media_command(["/usr/bin/ffmpeg", "-nostdin", "-v", "error", "-n", "-max_alloc", "134217728",
                           "-f", "png_pipe", "-i", str(source), "-frames:v", "1", "-vf",
                           f"scale={width}:{height}:flags=neighbor", "-threads", "1", str(output)])
            os.chmod(output, 0o600)
            if png_geometry(output) != [width, height]:
                raise ValueError("Preview PNG geometry does not match the requested size")
            source.unlink()
            artifact_sha = file_digest(output)
        return {"output": str(output), "geometry": [width, height], "source_sha256": source_sha,
                "artifact_sha256": artifact_sha,
                "mapping": {"image_origin": capture.get("image_origin", [0, 0]),
                            "scale": [image_width / width, image_height / height], "rounding": "floor"}}
    except BaseException:
        shutil.rmtree(folder)
        raise


def with_preview(result: dict, width: int, *, followup: bool = False) -> dict:
    if result.get("error") or result.get("ok") is False:
        return result
    capture = result["observation"] if followup else result
    started = time.monotonic_ns()
    try:
        capture["preview"] = make_preview(capture, width)
    except (OSError, KeyError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        capture["preview_error"] = str(exc)
    finally:
        result["timing"] = {**result.get("timing", {}), "preview_render_ms": (time.monotonic_ns() - started) / 1e6}
    return result

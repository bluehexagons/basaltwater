"""Bounded, read-only format observations for scrub version comparison."""

from __future__ import annotations

import os
from pathlib import Path

from lib.data_actions import HEX_DIGEST

TEXT_LIMIT = 24 * 1024
MEDIA_LIMIT = 96 * 1024 * 1024
IMAGE_LIMIT = 24 * 1024 * 1024
SAMPLE_BYTES = 4096
COMPARE_REPLY_BYTES = 384 * 1024
COMPARE_ACTION = "/actions/data/compare"
COMPARE_FIELDS = {"directory", "database", "file", "finding"}
ALTERNATE_FIELD = "alternate"
MEDIA_PATH = "/shares-data/preview"

TEXT_EXTENSIONS = {".txt", ".md", ".rst", ".log", ".csv", ".tsv", ".json", ".xml", ".svg", ".ini", ".conf", ".toml", ".yaml", ".yml"}
TEXT_FILENAMES = {".gitignore", ".gitattributes", ".dockerignore", "readme", "license", "makefile"}
MEDIA_TYPES = {
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif", ".webp": "image/webp",
    ".wav": "audio/wav", ".mp3": "audio/mpeg", ".oga": "audio/ogg", ".ogg": "audio/ogg", ".mp4": "video/mp4",
    ".m4v": "video/mp4", ".m4a": "audio/mp4", ".webm": "video/webm", ".ogv": "video/ogg",
}


def identity(info: os.stat_result) -> list[int]:
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def valid_comparison_fields(fields: dict) -> bool:
    if fields.keys() == COMPARE_FIELDS:
        return True
    return (fields.keys() == COMPARE_FIELDS | {ALTERNATE_FIELD}
            and isinstance(fields[ALTERNATE_FIELD], str) and HEX_DIGEST.fullmatch(fields[ALTERNATE_FIELD]) is not None)


def read_sample(descriptor: int, length: int, offset: int = 0) -> bytes:
    """Reject incomplete reads before drawing conclusions from a sample."""
    if length == 0:
        return b""
    sample = os.pread(descriptor, length, offset)
    if len(sample) != length:
        raise OSError("Incomplete file sample")
    return sample


def _matches(mime: str, start: bytes) -> bool:
    if mime in {"audio/wav", "image/webp"}:
        return start.startswith(b"RIFF") and start[8:12] == (b"WAVE" if mime == "audio/wav" else b"WEBP")
    if mime in {"video/mp4", "audio/mp4"}:
        return len(start) >= 16 and start[4:8] == b"ftyp"
    if mime == "audio/mpeg":
        return (start.startswith(b"ID3") and len(start) >= 10
                or len(start) >= 4 and start[0] == 0xff and start[1] & 0xe0 == 0xe0
                and start[1] & 0x06 != 0 and start[2] & 0xf0 not in {0, 0xf0})
    signatures = {
        "image/png": (b"\x89PNG\r\n\x1a\n",), "image/jpeg": (b"\xff\xd8\xff",), "image/gif": (b"GIF87a", b"GIF89a"),
        "audio/ogg": (b"OggS\x00",), "video/ogg": (b"OggS\x00",), "video/webm": (b"\x1a\x45\xdf\xa3",),
    }
    return start.startswith(signatures[mime])


def observe(descriptor: int, path: str, size: int) -> dict[str, str]:
    """Read at most a small text excerpt or a media header and footer."""
    file = Path(path)
    extension = file.suffix.casefold()
    if size == 0:
        return {"note": "This version is empty."}
    if extension in TEXT_EXTENSIONS or file.name.casefold() in TEXT_FILENAMES:
        raw = read_sample(descriptor, min(size, TEXT_LIMIT))
        try:
            # A bounded excerpt can end partway through a valid UTF-8 character.
            from codecs import getincrementaldecoder

            text = getincrementaldecoder("utf-8-sig")().decode(raw, final=size <= TEXT_LIMIT)
            if any(ord(char) < 32 and char not in "\t\r\n" for char in text):
                raise ValueError("binary controls")
        except ValueError:
            return {"note": "The sample is not plain UTF-8 text. It could use another encoding."}
        return {"text": text, "note": "Showing the first 24 KiB." if size > TEXT_LIMIT else ""}
    mime = MEDIA_TYPES.get(extension)
    if mime is None:
        return {"note": "Preview is unavailable for this file type."}
    start = read_sample(descriptor, min(size, 64))
    if not _matches(mime, start):
        return {"note": "The file header does not match its extension. The file may be damaged or mislabeled."}
    if mime in {"image/webp", "audio/wav"} and int.from_bytes(start[4:8], "little") + 8 > size:
        return {"note": "The RIFF header declares more bytes than the file contains. It appears truncated."}
    if mime == "image/png" and (size < 45 or start[8:16] != b"\x00\x00\x00\rIHDR"
            or read_sample(descriptor, 12, size - 12) != b"\x00\x00\x00\x00IEND\xaeB\x60\x82"):
        return {"note": "The PNG header or end marker is incomplete. The file may be damaged or have extra data."}
    image = mime.startswith("image/")
    if size > (IMAGE_LIMIT if image else MEDIA_LIMIT):
        return {"note": f"This file exceeds the {24 if image else 96} MiB preview limit."}
    return {"mime": mime}

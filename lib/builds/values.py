"""Checks for single values shared by the build controller, host and target.

Every participant must accept exactly the same identities, so these patterns
have one definition. Nothing here performs I/O or grants authority.
"""

from __future__ import annotations

import math
import os
import re
from typing import Any

from lib.validation import validate_no_control_characters


ID_PATTERN = re.compile(r"[0-9a-f]{32}")
SHA256_PATTERN = re.compile(r"[0-9a-f]{64}")
REUSE_KEY_PATTERN = re.compile(r"[0-9a-f]{64}-[0-9a-f]{64}")
REVISION_PATTERN = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
OWNER_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:@/-]{0,127}")
SLUG_PATTERN = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
TOKEN_PATTERN = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")


def build_owner(value: object) -> str:
    if not isinstance(value, str) or OWNER_PATTERN.fullmatch(value) is None:
        raise ValueError("Owner must be a safe label of 1–128 characters")
    validate_no_control_characters(value, "Owner")
    return value


def hexadecimal(value: object, label: str, pattern: re.Pattern[str] = ID_PATTERN) -> str:
    if not isinstance(value, str) or pattern.fullmatch(value) is None:
        raise ValueError(f"{label} must be lowercase hexadecimal")
    return value


def timestamp(value: object, label: str) -> float:
    if type(value) not in (int, float) or value < 0:
        raise ValueError(f"{label} must be a finite non-negative timestamp")
    try:
        converted = float(value)
    except OverflowError as exc:
        raise ValueError(f"{label} must be a finite non-negative timestamp") from exc
    if not math.isfinite(converted):
        raise ValueError(f"{label} must be a finite non-negative timestamp")
    return converted


def bounded_integer(value: object, minimum: int, maximum: int, label: str) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"{label} is outside supported limits")
    return value


def exact_record(value: object, fields: set[str], where: str) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != fields:
        raise ValueError(f"{where}: missing or unsupported fields")
    return value


def file_identity(info: os.stat_result) -> tuple[int, ...]:
    """Return what must stay equal for a file to be the same, unmodified one."""
    return (
        info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_nlink,
        info.st_size, info.st_mtime_ns, info.st_ctime_ns,
    )

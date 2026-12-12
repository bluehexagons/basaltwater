"""Bounded, redacted observations from the service account's T3 logs."""

from __future__ import annotations

from contextlib import ExitStack
from datetime import datetime
import os
import re
import stat

from lib.atomic_io import parse_json
from lib.types import JSONDict
from lib.validation import validate_filesystem_path, validate_network_ip


_TAIL_BYTES = 64 * 1024


def _log_lines(home: str, name: str) -> list[bytes]:
    """Read complete lines only. Diagnostics must tolerate rotation and missing logs."""
    try:
        validate_filesystem_path(home)
        with ExitStack() as stack:
            directory = None
            for part in (home, ".t3", "userdata", "logs"):
                directory = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
                stack.callback(os.close, directory)
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            stack.callback(os.close, fd)
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
                return []
            offset = max(0, info.st_size - _TAIL_BYTES)
            lines = os.pread(fd, _TAIL_BYTES, offset).split(b"\n")
            return lines[1:-1] if offset else lines[:-1]
    except (OSError, ValueError):
        return []


def repeated_sleep_denials(home: str) -> bool:
    """Only count access denials from T3's own keep-awake retry messages."""
    denials = 0
    pending = False
    for line in _log_lines(home, "boot-service.log"):
        if line.startswith(b"["):
            if any(marker in line for marker in (
                b"): Listening on ", b"): keep-awake holding sleep inhibitor",
                b"): keep-awake released sleep inhibitor",
            )):
                denials = 0
            pending = b"): keep-awake sleep inhibitor stopped" in line
        elif pending and b"KeepAwakeInhibitorExited:" in line and b"Failed to inhibit: Access denied" in line:
            denials += 1
            pending = False
    return denials >= 2


def _registration(start: str, end: str, output: str, ipv6_failed: bool) -> JSONDict | None:
    address = re.search(r"\bip=([0-9a-fA-F:.]+)(?=\s|$)", output)
    protocol = re.search(r"\bprotocol=(http2|quic)(?=\s|$)", output)
    if not address or not protocol or not start.endswith("Z") or not end.endswith("Z"):
        return None
    try:
        ip = validate_network_ip(address[1])
        elapsed = datetime.fromisoformat(end[:-1]) - datetime.fromisoformat(start[:-1])
    except (ValueError, TypeError):
        return None
    if elapsed.total_seconds() < 0:
        return None
    return {
        "registration_ms": round(elapsed.total_seconds() * 1000),
        "address_family": "ipv6" if ":" in ip else "ipv4",
        "protocol": protocol[1],
        "ipv6_dial_failed": ipv6_failed,
    }


def relay_startup(home: str) -> JSONDict | None:
    """Measure the latest relay process's first registration, excluding reconnects."""
    pid = None
    start = ""
    ipv6_failed = False
    result = None
    for line in _log_lines(home, "relay-client.ndjson"):
        try:
            event = parse_json(line)
        except ValueError:
            continue
        message = event.get("message") if isinstance(event, dict) else None
        if not isinstance(message, list) or len(message) != 2 or not isinstance(message[1], dict):
            continue
        label, fields = message
        process = fields.get("pid")
        timestamp = event.get("timestamp")
        if label == "Relay client process started; waiting for tunnel connection":
            result = None
            ipv6_failed = False
            pid = process if type(process) is int and process > 0 else None
            start = timestamp if isinstance(timestamp, str) else ""
            continue
        if type(process) is not int or process != pid:
            continue
        output = fields.get("output")
        if label == "Relay client stopped":
            pid = None
            result = None
        elif start and label == "Relay client reported a transport warning" and isinstance(output, str):
            if re.search(r"dial tcp \[[0-9a-fA-F]{0,4}:[0-9a-fA-F:]{1,38}\]:\d+:", output):
                ipv6_failed = True
        elif start and label == "Relay client tunnel connection registered":
            if isinstance(timestamp, str) and isinstance(output, str):
                result = _registration(start, timestamp, output, ipv6_failed)
            start = ""
    return result

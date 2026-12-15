"""Bounded, redacted observations from the service account's T3 logs."""

from __future__ import annotations

from contextlib import ExitStack
from datetime import datetime
import os
import re
import stat

from lib.atomic_io import DEFAULT_JSON_MAX_BYTES, parse_json, read_json_file
from lib.setup_directories import directory_fd
from lib.types import JSONDict
from lib.validation import validate_filesystem_path, validate_network_ip


_TAIL_BYTES = 64 * 1024
_POLICY_DIR = "/etc/t3code"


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


def _keep_awake_turned_off(home: str) -> bool:
    """An explicit live opt-out can leave old denials in an otherwise quiet log."""
    try:
        with directory_fd(os.path.join(home, ".t3", "userdata")) as directory:
            fd = os.open("settings.json", os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory)
            try:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1:
                    return False
                data = os.read(fd, DEFAULT_JSON_MAX_BYTES + 1)
            finally:
                os.close(fd)
        if len(data) > DEFAULT_JSON_MAX_BYTES:
            return False
        settings = parse_json(data)
        if not isinstance(settings, dict) or settings.get("keepAwakeWhileAgentsWork") is not False:
            return False
        # A locked machine setting takes precedence over the user's saved value.
        try:
            with directory_fd(_POLICY_DIR) as directory:
                policy = read_json_file("policy.json", dir_fd=directory)
        except FileNotFoundError:
            return True
        entries = policy.get("settings", {}) if isinstance(policy, dict) else None
        if not isinstance(entries, dict):
            return False
        power = entries.get("keepAwakeWhileAgentsWork", {})
        return isinstance(power, dict) and (power.get("locked") is not True or power.get("value") is False)
    except (OSError, ValueError):
        return False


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
    return denials >= 2 and not _keep_awake_turned_off(home)


def _ipv6_dial_error(output: str) -> str | None:
    """Keep a fixed error category, never the dial address or provider text."""
    dial = re.search(r"\bdial tcp \[([0-9a-fA-F:.]{2,45})\]:[0-9]{1,5}: ", output)
    if dial is None:
        return None
    try:
        if ":" not in validate_network_ip(dial[1]):
            return None
    except ValueError:
        return None
    reason = output[dial.end():].removeprefix("connect: ")
    for message, code in (
        ("no route to host", "no_route_to_host"),
        ("network is unreachable", "network_unreachable"),
        ("i/o timeout", "timeout"),
    ):
        if reason.startswith(message):
            return code
    return "other"


def _registration(start: str, end: str, output: str, ipv6_error: str | None) -> JSONDict | None:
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
        "ipv6_dial_failed": ipv6_error is not None,
        **({"ipv6_dial_error": ipv6_error} if ipv6_error else {}),
    }


def relay_startup(home: str) -> JSONDict | None:
    """Measure the latest relay process's first registration, excluding reconnects."""
    pid = None
    start = ""
    ipv6_error = None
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
            ipv6_error = None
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
            ipv6_error = _ipv6_dial_error(output) or ipv6_error
        elif start and label == "Relay client tunnel connection registered":
            if isinstance(timestamp, str) and isinstance(output, str):
                result = _registration(start, timestamp, output, ipv6_error)
            start = ""
    return result

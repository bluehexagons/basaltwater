#!/usr/bin/env python3
"""Keep T3 Code startup credentials out of persistent service logs."""

from __future__ import annotations

import argparse
import hashlib
import os
from pathlib import Path
import pwd
import re
import shlex
import signal
import stat
import subprocess
import sys
import tempfile
import threading
from typing import BinaryIO, Iterator

SOURCE_ROOT = str(Path(__file__).resolve().parents[2])
if SOURCE_ROOT not in sys.path:
    sys.path.insert(0, SOURCE_ROOT)

from lib.diagnostic_redaction import redact_diagnostic_text
from lib.t3code_state import (
    T3_STATE_RECOVERY,
    T3_USER_UNIT_RELATIVE,
    managed_debian_t3_base,
    t3_base_dir_arguments,
    t3_v2_database,
)
from lib.validation import validate_filesystem_path


_REDACTED = "[redacted]"
_REDACT_PREFIX_GROUP = rf"\g<prefix>{_REDACTED}"
_REDACT_FIRST_GROUP = rf"\g<1>{_REDACTED}"
_LOG_RELATIVE_PATH = Path(".t3/userdata/logs/boot-service.log")
_LOG_FILTER_MARKER = ".basaltwater-t3-log-filter"
_SERVICE_LOG_ROTATION = re.compile(r"^boot-service\.log\.[1-9][0-9]*$")
_TERMINAL_ESCAPE = re.compile(
    r"\x1b(?:\][^\x07\x1b]*(?:\x07|\x1b\\)|\[[0-?]*[ -/]*[@-~])"
)
_SENSITIVE_FIELD = re.compile(
    # Anchor the optional key prefix to a quote or non-identifier boundary so
    # long non-matching identifiers cannot trigger quadratic re-scanning.
    r"(?i)(?P<prefix>(?:['\"]|(?<![a-z0-9_-]))[a-z0-9_-]*"
    r"(?:api[_-]?key|authorization|cookie|credential|pairing[_-]?url|"
    r"pairurl|password|secret|token)['\"]?\s*[:=]\s*)"
    r"(?P<value>\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'|\[redacted\]|[^\s,;}\]]+)"
)
_PLAIN_SECRET_LABEL = re.compile(
    # Foreground T3 serves a pairing URL and wraps it in an app link.
    r"(?i)(?P<prefix>\b(?:access\s+token|app\s+link|authorization|cookie|credential|"
    r"pairing\s+url|pairurl|password|refresh\s+token|token)\s*[:=]\s*).*$"
)
_BEARER_TOKEN = re.compile(r"(?i)(\bbearer\s+)\S+")
_QR_CHARACTERS = frozenset(" \t\r\n█▀▄")
_QR_MARKERS = frozenset("█▀▄")
_MAX_UNIT_BYTES = 256 * 1024
# The service drop-in also hashes this file. Update it when shared rules need
# to be applied to retained logs on the next managed service start.
_FILTER_REVISION = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
_PRIVATE_KEY_START = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")
_PRIVATE_KEY_END = re.compile(r"-----END [A-Z0-9 ]*PRIVATE KEY-----")


class T3ServiceError(RuntimeError):
    """A safe-to-log failure while resolving or supervising the T3 service."""


def _redact_field(match: re.Match[str]) -> str:
    value = match["value"]
    if value.startswith('"'):
        replacement = f'"{_REDACTED}"'
    elif value.startswith("'"):
        replacement = f"'{_REDACTED}'"
    else:
        replacement = _REDACTED
    return match["prefix"] + replacement


def redact_line(line: str) -> str:
    """Redact credential fields and terminal QR rows from one output line."""

    # Color codes can split a label from its delimiter, and OSC hyperlinks can
    # contain a credential URL separate from the visible text. Persistent logs
    # need neither form of terminal formatting.
    if "\x1b" in line:
        line = _TERMINAL_ESCAPE.sub("", line)
    line = redact_diagnostic_text(line)
    if not line.isascii():
        qr_characters = set(line.rstrip("\r\n"))
        if qr_characters <= _QR_CHARACTERS and qr_characters & _QR_MARKERS:
            return ""
    redacted = line
    if ":" in redacted or "=" in redacted:
        redacted = _SENSITIVE_FIELD.sub(_redact_field, redacted)
        redacted = _PLAIN_SECRET_LABEL.sub(_REDACT_PREFIX_GROUP, redacted)
    return _BEARER_TOKEN.sub(_REDACT_FIRST_GROUP, redacted)


def _filtered_lines(source: BinaryIO) -> Iterator[tuple[bytes, bytes]]:
    in_private_key = False
    for raw_line in source:
        decoded = raw_line.decode("utf-8", errors="surrogateescape")
        plain_line = _TERMINAL_ESCAPE.sub("", decoded) if "\x1b" in decoded else decoded
        if in_private_key:
            end = _PRIVATE_KEY_END.search(plain_line)
            if end is None:
                yield raw_line, b""
                continue
            plain_line = plain_line[end.end():].lstrip(" \t")
            in_private_key = False
            if not plain_line.strip():
                yield raw_line, b""
                continue
        # A complete block can be followed by another opening on the same line.
        if "PRIVATE KEY-----" in plain_line:
            offset = 0
            while start := _PRIVATE_KEY_START.search(plain_line, offset):
                end = _PRIVATE_KEY_END.search(plain_line, start.end())
                if end is None:
                    in_private_key = True
                    break
                offset = end.end()
        safe_line = redact_line(plain_line)
        if in_private_key and plain_line.endswith("\n") and not safe_line.endswith("\n"):
            safe_line += "\n"
        yield raw_line, safe_line.encode("utf-8", errors="surrogateescape")


def filter_stream(source: BinaryIO, destination: BinaryIO) -> None:
    """Copy a child stream while redacting credentials before writing."""

    for _raw_line, safe_line in _filtered_lines(source):
        if safe_line:
            destination.write(safe_line)
            destination.flush()


def parse_systemd_exec_start(contents: str) -> list[str]:
    """Read the single upstream ExecStart command from a T3 user unit."""

    in_service = False
    commands: list[str] = []
    for line in contents.splitlines():
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            in_service = stripped == "[Service]"
            continue
        if not in_service or stripped.startswith(("#", ";")):
            continue
        if stripped.startswith("ExecStart="):
            value = stripped[len("ExecStart=") :]
            if not value:
                commands.clear()
            else:
                commands.append(value)

    if len(commands) != 1:
        raise T3ServiceError("The T3 user service has no single upstream start command")
    try:
        arguments = shlex.split(commands[0], posix=True)
    except ValueError as exc:
        raise T3ServiceError("The T3 user service start command is malformed") from exc
    if not arguments or not os.path.isabs(arguments[0]):
        raise T3ServiceError("The T3 user service start command is not an absolute path")
    # Undo systemd's literal specifier and environment markers. Popen does not
    # perform systemd expansion, so doubled dollars must also be decoded.
    decoded_arguments = [
        argument.replace("%%", "%").replace("$$", "$") for argument in arguments
    ]
    try:
        validate_filesystem_path(decoded_arguments[0], must_exist=True)
    except ValueError as exc:
        raise T3ServiceError("The T3 user service executable path is invalid or unavailable") from exc
    return decoded_arguments


def resolve_upstream_command(home: str | os.PathLike[str]) -> list[str]:
    """Resolve T3's current command from its own service file, not a pinned CLI."""

    unit_path = Path(home) / T3_USER_UNIT_RELATIVE
    validate_filesystem_path(str(unit_path), must_exist=True)
    try:
        info = unit_path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_UNIT_BYTES:
            raise T3ServiceError("The T3 user service file is not a regular unit")
        contents = unit_path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise T3ServiceError("The T3 user service file could not be read") from exc
    command = parse_systemd_exec_start(contents)
    if not os.path.isfile(command[0]) or not os.access(command[0], os.X_OK):
        raise T3ServiceError("The T3 user service executable is unavailable")
    return command


def sanitize_existing_log(path: str | os.PathLike[str]) -> bool:
    """Redact a stopped service log in place, preserving open append handles."""

    log_path = Path(path)
    validate_filesystem_path(str(log_path), must_exist=False)
    try:
        original_info = log_path.lstat()
    except FileNotFoundError:
        return False
    if (
        not stat.S_ISREG(original_info.st_mode)
        or original_info.st_uid != os.geteuid()
    ):
        return False

    temporary_path: str | None = None
    changed = False
    try:
        descriptor, temporary_path = tempfile.mkstemp(
            prefix=f".{log_path.name}-redact-",
            dir=str(log_path.parent),
        )
        with os.fdopen(descriptor, "wb") as destination:
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
            source_descriptor = os.open(log_path, flags)
            with os.fdopen(source_descriptor, "rb") as source:
                source_info = os.fstat(source.fileno())
                if (source_info.st_dev, source_info.st_ino) != (
                    original_info.st_dev,
                    original_info.st_ino,
                ):
                    raise T3ServiceError("The T3 service log changed during sanitization")
                for raw_line, safe_line in _filtered_lines(source):
                    if safe_line != raw_line:
                        changed = True
                    destination.write(safe_line)
            if not changed:
                return False
            destination.flush()
            os.fsync(destination.fileno())
        write_flags = os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
        write_descriptor = os.open(log_path, write_flags)
        with os.fdopen(write_descriptor, "wb") as destination:
            write_info = os.fstat(destination.fileno())
            if (write_info.st_dev, write_info.st_ino) != (
                original_info.st_dev,
                original_info.st_ino,
            ):
                raise T3ServiceError("The T3 service log changed during sanitization")
            os.ftruncate(destination.fileno(), 0)
            os.lseek(destination.fileno(), 0, os.SEEK_SET)
            with open(temporary_path, "rb") as sanitized:
                while chunk := sanitized.read(64 * 1024):
                    destination.write(chunk)
            destination.flush()
            os.fsync(destination.fileno())
        return True
    except T3ServiceError:
        raise
    except OSError as exc:
        raise T3ServiceError("The existing T3 service log could not be sanitized") from exc
    finally:
        if temporary_path is not None:
            try:
                os.unlink(temporary_path)
            except FileNotFoundError:
                pass


def sanitize_managed_log(home: str | os.PathLike[str]) -> bool:
    """Sanitize the old log once per filter version before the service starts."""

    logs_dir = Path(home) / _LOG_RELATIVE_PATH.parent
    log_path = Path(home) / _LOG_RELATIVE_PATH
    marker_path = logs_dir / _LOG_FILTER_MARKER
    if logs_dir.is_symlink() or not logs_dir.is_dir():
        return False
    try:
        marker_info = marker_path.lstat()
        if (
            stat.S_ISREG(marker_info.st_mode)
            and marker_info.st_uid == os.geteuid()
            and marker_path.read_text(encoding="ascii") == f"{_FILTER_REVISION}\n"
        ):
            return False
    except FileNotFoundError:
        pass
    except (OSError, UnicodeError):
        pass

    try:
        log_paths = [
            path
            for path in logs_dir.iterdir()
            if path.name == _LOG_RELATIVE_PATH.name
            or _SERVICE_LOG_ROTATION.fullmatch(path.name)
        ]
    except OSError as exc:
        raise T3ServiceError("The existing T3 service logs could not be listed") from exc
    eligible = True
    sanitized = False
    for service_log in log_paths:
        try:
            log_info = service_log.lstat()
        except FileNotFoundError:
            continue
        if (
            not stat.S_ISREG(log_info.st_mode)
            or log_info.st_uid != os.geteuid()
        ):
            eligible = False
            continue
        sanitized = sanitize_existing_log(service_log) or sanitized

    if not eligible or marker_path.is_symlink() or (
        marker_path.exists() and not marker_path.is_file()
    ):
        return sanitized
    try:
        descriptor, temporary_path = tempfile.mkstemp(
            prefix=f".{_LOG_FILTER_MARKER}-",
            dir=str(logs_dir),
        )
    except OSError as exc:
        raise T3ServiceError("The T3 service log-filter marker could not be created") from exc
    try:
        with os.fdopen(descriptor, "w", encoding="ascii") as marker:
            marker.write(f"{_FILTER_REVISION}\n")
            marker.flush()
            os.fsync(marker.fileno())
            os.fchmod(marker.fileno(), 0o600)
        os.replace(temporary_path, marker_path)
    except OSError as exc:
        raise T3ServiceError("The T3 service log-filter marker could not be written") from exc
    finally:
        try:
            os.unlink(temporary_path)
        except FileNotFoundError:
            pass
    return sanitized


def _run_filtered_command(
    command: list[str],
    *,
    stdout: BinaryIO,
    stderr: BinaryIO,
) -> int:
    """Run T3 and filter both output streams without buffering the service log."""

    try:
        # BufferedReader avoids RawIOBase.readline()'s 1-byte read() loop while
        # still returning each newline-terminated write from a pipe immediately.
        process = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=-1,
        )
    except OSError as exc:
        raise T3ServiceError("The T3 service command could not be started") from exc

    output_lock = threading.Lock()
    stream_errors: list[OSError] = []

    def pump(source: BinaryIO | None, destination: BinaryIO) -> None:
        if source is None:
            return
        try:
            for _raw_line, safe_line in _filtered_lines(source):
                if safe_line:
                    with output_lock:
                        destination.write(safe_line)
                        destination.flush()
        except OSError as exc:
            stream_errors.append(exc)
            if process.poll() is None:
                process.terminate()
        finally:
            source.close()

    readers = [
        threading.Thread(target=pump, args=(process.stdout, stdout), daemon=True),
        threading.Thread(target=pump, args=(process.stderr, stderr), daemon=True),
    ]
    previous_handlers: dict[int, object] = {}

    def forward_signal(signum: int, _frame: object) -> None:
        if process.poll() is None:
            try:
                process.send_signal(signum)
            except ProcessLookupError:
                pass

    for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        previous_handlers[signum] = signal.signal(signum, forward_signal)
    try:
        for reader in readers:
            reader.start()
        return_code = process.wait()
        for reader in readers:
            reader.join()
    finally:
        for signum, handler in previous_handlers.items():
            signal.signal(signum, handler)
        if process.poll() is None:
            process.terminate()
            process.wait()
    if stream_errors:
        raise T3ServiceError("The T3 service output could not be filtered")
    return return_code if return_code >= 0 else 128 + abs(return_code)


def _current_home() -> Path:
    try:
        return Path(pwd.getpwuid(os.getuid()).pw_dir)
    except (KeyError, OSError) as exc:
        raise T3ServiceError("The T3 service user's home directory is unavailable") from exc


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("upstream", "exec", "sanitize-log"))
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)

    try:
        if args.mode == "exec":
            command = args.command
            if command and command[0] == "--":
                command = command[1:]
            if not command or not os.path.isabs(command[0]):
                raise T3ServiceError("The managed T3 service command is invalid")
            if command[1:2] == ["serve"]:
                bases = list(t3_base_dir_arguments(command[2:]))
                if len(bases) != 1 or not os.path.isabs(bases[0]):
                    raise T3ServiceError(f"Could not verify the managed T3 web data directory. {T3_STATE_RECOVERY}")
                t3_v2_database(Path(bases[0]), uid=os.getuid())
        else:
            home = _current_home()
            base = managed_debian_t3_base(home)
            if os.environ.get("T3CODE_HOME", str(base)) != str(base):
                raise T3ServiceError(
                    f"The effective T3CODE_HOME differs from the managed service data directory. {T3_STATE_RECOVERY}"
                )
            t3_v2_database(base, uid=os.getuid(), allow_symlinks=True)
            if args.mode == "sanitize-log":
                sanitize_managed_log(home)
                return 0
            command = resolve_upstream_command(home)
        return _run_filtered_command(
            command,
            stdout=sys.stdout.buffer,
            stderr=sys.stderr.buffer,
        )
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

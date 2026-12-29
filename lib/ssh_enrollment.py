"""Explicit SSH host-key enrollment for workspace-managed connections."""

from __future__ import annotations

import base64
import binascii
import hashlib
import os
import re
import subprocess
from contextlib import ExitStack
from typing import Callable, Optional, Sequence

from lib.atomic_io import write_text_atomic
from lib.concurrency import resource_lock
from lib.ssh_utils import get_workspace_known_hosts_path
from lib.validation import validate_filesystem_path
from lib.validators import validate_host


_SUPPORTED_HOST_KEY_TYPES = {
    "ecdsa-sha2-nistp256",
    "ecdsa-sha2-nistp384",
    "ecdsa-sha2-nistp521",
    "ssh-ed25519",
    "ssh-rsa",
}
_SHA256_FINGERPRINT_PATTERN = re.compile(r"^SHA256:[A-Za-z0-9+/]{43}$")


def _fingerprint(scan: str) -> str:
    result = subprocess.run(
        ["ssh-keygen", "-lf", "-"],
        input=scan,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0 or not result.stdout.strip():
        raise RuntimeError("could not calculate the SSH host-key fingerprint")
    return result.stdout.strip()


def public_key_fingerprint(key: str) -> str:
    """Return just the fingerprint of one OpenSSH public identity, without its comment."""
    if (not key.startswith(("ssh-", "ecdsa-", "sk-"))
            or any(ord(char) < 32 or ord(char) == 127 for char in key)):
        raise ValueError("Expected one OpenSSH public key")
    fields = _fingerprint(key + "\n").split()
    if len(fields) < 2 or not _SHA256_FINGERPRINT_PATTERN.fullmatch(fields[1]):
        raise ValueError("Expected a SHA-256 fingerprint for the public key")
    return fields[1]


def _known_hosts_name(host: str, port: int) -> str:
    return host if port == 22 else f"[{host}]:{port}"


def _normalize_scan(host: str, scan: str, port: int) -> tuple[str, str]:
    """Require one distinct Ed25519 key for the requested host and port."""
    expected_name = _known_hosts_name(host, port)
    normalized_lines: set[str] = set()
    for raw_line in scan.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        fields = line.split()
        if len(fields) < 3:
            raise RuntimeError("SSH host-key scan returned an invalid entry")
        scanned_name, key_type, key_data = fields[:3]
        if scanned_name != expected_name:
            raise RuntimeError(
                f"SSH host-key scan returned an unexpected host: {scanned_name}"
            )
        if key_type != "ssh-ed25519":
            raise RuntimeError(
                f"SSH host-key scan returned an unsupported key type: {key_type}"
            )
        normalized_lines.add(f"{expected_name} {key_type} {key_data}")
    if not normalized_lines:
        raise RuntimeError("SSH host-key scan returned no usable keys")
    if len(normalized_lines) != 1:
        raise RuntimeError("SSH host-key scan returned multiple Ed25519 keys for the same address")
    normalized, = normalized_lines
    return normalized, _fingerprint(normalized)


def _matching_known_host_lines(path: str, host_name: str) -> set[str]:
    """Return plain or hashed known_hosts entries matching ``host_name``."""
    result = subprocess.run(
        ["ssh-keygen", "-F", host_name, "-f", path],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode not in {0, 1} or result.stderr:
        raise RuntimeError("could not inspect existing SSH host keys")
    return {
        line.strip()
        for line in result.stdout.splitlines()
        if line.strip() and not line.startswith("#")
    }


def is_host_key_enrolled(
    host: str,
    *,
    port: int = 22,
    known_hosts_path: Optional[str] = None,
) -> bool:
    """Return whether a known_hosts file contains an entry for ``host``."""

    if not validate_host(host):
        raise ValueError(f"Invalid host: {host}")
    if not 1 <= port <= 65535:
        raise ValueError("SSH port must be between 1 and 65535")

    path = known_hosts_path or get_workspace_known_hosts_path()
    if not os.path.isfile(path):
        return False
    return bool(_matching_known_host_lines(path, _known_hosts_name(host, port)))


def _without_host_pins(content: str, matches: set[str], host: str, path: str) -> str:
    retained: list[str] = []
    for line in content.splitlines(keepends=True):
        if line.strip() not in matches:
            retained.append(line)
            continue
        names = line.split(maxsplit=1)[0]
        if names.startswith("@") or any(char in names for char in "*?!"):
            raise RuntimeError(f"Review marked or pattern SSH entries for {host} in {path} before rotating")
        if names.startswith("|"):
            continue  # OpenSSH already matched this single hashed name.
        aliases = [name for name in names.split(",") if name.lower() != host.lower()]
        if aliases:
            retained.append(line.replace(names, ",".join(aliases), 1))
    return "".join(retained)


def _persist_scan(
    host: str,
    scan: str,
    port: int,
    paths: Sequence[str],
) -> list[str]:
    """Rotate a verified host while preserving other names and trust rules."""
    host_name = _known_hosts_name(host, port)
    known_hosts_paths = sorted({os.path.abspath(os.path.expanduser(path)) for path in paths})
    with ExitStack() as stack:
        for path in known_hosts_paths:
            stack.enter_context(resource_lock("known-hosts", path, wait=True))
        updates: dict[str, str] = {}
        for path in known_hosts_paths:
            existing = _read_known_hosts(path)
            content = existing or ""
            if existing is not None:
                matches = _matching_known_host_lines(path, host_name)
                content = _without_host_pins(content, matches, host_name, path)
            separator = "\n" if content and not content.endswith("\n") else ""
            content += separator + scan + "\n"
            if content != existing:
                updates[path] = content
        for path, content in updates.items():
            os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
            write_text_atomic(path, content, mode=0o600)
    return known_hosts_paths


def _read_known_hosts(path: str) -> str | None:
    validate_filesystem_path(path)
    parent = os.path.dirname(path)
    if os.path.lexists(parent) and (os.path.islink(parent) or not os.path.isdir(parent)):
        raise RuntimeError(f"refusing unsafe SSH directory: {parent}")
    if os.path.lexists(path) and (os.path.islink(path) or not os.path.isfile(path)):
        raise RuntimeError(f"refusing unsafe known_hosts file: {path}")
    if not os.path.isfile(path):
        return None
    with open(path, encoding="utf-8", newline="") as file_obj:
        return file_obj.read()


def require_replaceable_pins(host: str, paths: Sequence[str]) -> None:
    """Fail early when a trust file needs manual review before ``host`` can be repinned."""
    if not validate_host(host):
        raise ValueError(f"Invalid host: {host}")
    for path in sorted({os.path.abspath(os.path.expanduser(path)) for path in paths}):
        content = _read_known_hosts(path)
        if content is not None:
            _without_host_pins(content, _matching_known_host_lines(path, host), host, path)


def forget_host_pins(host: str, paths: Sequence[str]) -> list[str]:
    """Remove a retired machine's plain pins; return the files that changed."""
    if not validate_host(host):
        raise ValueError(f"Invalid host: {host}")
    known_hosts_paths = sorted({os.path.abspath(os.path.expanduser(path)) for path in paths})
    with ExitStack() as stack:
        for path in known_hosts_paths:
            stack.enter_context(resource_lock("known-hosts", path, wait=True))
        updates: dict[str, str] = {}
        for path in known_hosts_paths:
            existing = _read_known_hosts(path)
            if existing is not None:
                content = _without_host_pins(existing, _matching_known_host_lines(path, host), host, path)
                if content != existing:
                    updates[path] = content
        for path, content in updates.items():
            write_text_atomic(path, content, mode=0o600)
    return list(updates)


def pin_verified_ed25519_key(
    host: str,
    public_key: str,
    paths: Sequence[str],
    *,
    additional_public_keys: Sequence[str] = (),
    confirm_replacement: Callable[[str], bool] | None = None,
) -> list[str]:
    """Pin a management-channel key, letting the caller decide on conflicting pins."""
    if not validate_host(host):
        raise ValueError(f"Invalid host: {host}")
    lines = public_key.strip().splitlines()
    fields = lines[0].split() if len(lines) == 1 else []
    if len(fields) < 2 or fields[0] != "ssh-ed25519" or len(fields[1]) != 68:
        raise ValueError("expected one Ed25519 SSH public key")
    try:
        blob = base64.b64decode(fields[1], validate=True)
    except binascii.Error as exc:
        raise ValueError("invalid Ed25519 SSH public key encoding") from exc
    if len(blob) != 51 or not blob.startswith(b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20"):
        raise ValueError("invalid Ed25519 SSH public key data")
    fingerprint = "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode("ascii").rstrip("=")
    reported_fingerprint = f"Proxmox reports Ed25519 {fingerprint}."

    key = tuple(fields[:2])
    verified_keys = {key}
    for line in additional_public_keys:
        fields = line.split()
        if (
            len(line) > 8192 or len(line.strip().splitlines()) != 1
            or len(fields) < 2 or fields[0] == "ssh-ed25519"
            or fields[0] not in _SUPPORTED_HOST_KEY_TYPES
        ):
            raise ValueError("invalid alternate SSH host key reported by guest")
        alternate_key = tuple(fields[:2])
        _fingerprint(f"{host} {' '.join(alternate_key)}")
        verified_keys.add(alternate_key)

    known_hosts_paths = sorted({os.path.abspath(os.path.expanduser(path)) for path in paths})
    with ExitStack() as stack:
        for path in known_hosts_paths:
            stack.enter_context(resource_lock("known-hosts", path, wait=True))
        updates: dict[str, str] = {}
        snapshots: dict[str, str | None] = {}
        conflicts: list[str] = []
        for path in known_hosts_paths:
            existing = _read_known_hosts(path)
            snapshots[path] = existing
            content = existing or ""
            matches = _matching_known_host_lines(path, host) if existing is not None else set()
            matching_keys = set()
            stale_lines = set()
            key_types = set()
            for line in matches:
                entry_key = tuple(line.split()[1:3])
                if line.startswith("@"):
                    key_types.add("marked entry")
                elif entry_key in verified_keys:
                    matching_keys.add(entry_key)
                    continue
                else:
                    key_types.add(entry_key[0] if entry_key and entry_key[0] in _SUPPORTED_HOST_KEY_TYPES
                                  else "unrecognized entry")
                stale_lines.add(line)
            if stale_lines:
                detail = f"conflicting SSH host key for {host} in {path} ({', '.join(sorted(key_types))})."
                if confirm_replacement is None:
                    raise RuntimeError(
                        f"{detail} {reported_fingerprint} Verify it at the guest console, "
                        f"then run basaltw ssh-key enroll {host} --fingerprint {fingerprint} "
                        "--also-user-known-hosts before retrying"
                    )
                content = _without_host_pins(content, stale_lines, host, path)
                conflicts.append(detail)
            if key not in matching_keys:
                separator = "\n" if content and not content.endswith("\n") else ""
                content += separator + f"{host} {' '.join(key)}\n"
            if content != existing:
                updates[path] = content
        if confirm_replacement is not None and conflicts:
            detail = "\n".join([*conflicts, reported_fingerprint])
            if not confirm_replacement(detail):
                raise RuntimeError("SSH host-key replacement declined")
            for path, previous in snapshots.items():
                if _read_known_hosts(path) != previous:
                    raise RuntimeError(f"SSH trust file changed during confirmation: {path}. Retry setup.")
        for path, content in updates.items():
            os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
            write_text_atomic(path, content, mode=0o600)
    return known_hosts_paths


def enroll_host_key(
    host: str,
    *,
    port: int = 22,
    assume_yes: bool = False,
    expected_fingerprint: Optional[str] = None,
    also_user_known_hosts: bool = False,
    input_fn: Optional[Callable[[str], str]] = None,
) -> int:
    """Scan, display, and optionally persist a host key after confirmation."""
    if not validate_host(host):
        raise ValueError(f"Invalid host: {host}")
    if not 1 <= port <= 65535:
        raise ValueError("SSH port must be between 1 and 65535")
    if also_user_known_hosts and expected_fingerprint is None:
        raise ValueError("--also-user-known-hosts requires an independently verified --fingerprint")
    if (
        expected_fingerprint is not None
        and not _SHA256_FINGERPRINT_PATTERN.fullmatch(expected_fingerprint)
    ):
        raise ValueError("Expected fingerprint must use the OpenSSH SHA256:... format")

    result = subprocess.run(
        [
            "ssh-keyscan",
            "-T",
            "10",
            "-t",
            "ed25519",
            "-p",
            str(port),
            host,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    scan = result.stdout.strip()
    if result.returncode != 0 or not scan:
        detail = result.stderr.strip() or "no host key was returned"
        print(f"Error enrolling {host}: {detail}")
        return 1

    try:
        normalized_scan, fingerprints = _normalize_scan(host, scan, port)
    except RuntimeError as exc:
        print(f"Error enrolling {host}: {exc}")
        return 1

    print(f"SSH host-key fingerprint for {host}:{port}:")
    print(fingerprints)
    if expected_fingerprint is not None:
        observed = {
            field
            for line in fingerprints.splitlines()
            for field in line.split()
            if field.startswith("SHA256:")
        }
        if expected_fingerprint not in observed:
            print(
                f"Error enrolling {host}: pinned fingerprint mismatch "
                f"(expected {expected_fingerprint})"
            )
            return 1
    elif not assume_yes:
        response = (input_fn or input)(
            "Verify this fingerprint out of band and enroll it? [y/N] "
        )
        if response.strip().lower() not in {"y", "yes"}:
            print("Cancelled; no host key was saved.")
            return 1

    paths = [get_workspace_known_hosts_path()]
    if also_user_known_hosts:
        paths.append("~/.ssh/known_hosts")
    try:
        for path in _persist_scan(host, normalized_scan, port, paths):
            print(f"Enrolled host key in {path}")
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"Error enrolling {host}: {exc}")
        return 1
    if not also_user_known_hosts:
        print("Plain ssh uses ~/.ssh/known_hosts unless configured to use the basaltwater workspace file.")
    return 0

"""Compatibility helpers for upstream T3 Code service runtime state."""

from __future__ import annotations

from collections.abc import Callable
import json
import os
import re
from subprocess import CompletedProcess

from lib.local_http import read_loopback_json
from lib.validation import validate_filesystem_path


# Protocols 2 through 4 have the activeVersion state field and runtime layouts
# understood below. Later protocol numbers may keep those fields and layouts;
# active runtime selection checks both before returning an executable.
T3_MINIMUM_ACTIVE_SERVICE_PROTOCOL = 2

# State-changing and destructive maintenance remains restricted to protocols
# whose complete state semantics have been reviewed here.
# Protocol 4 (T3 0.1.10) coordinates selection writes and unit reconciliation;
# its durable activeVersion/update records retain protocol 3's semantics.
T3_KNOWN_SERVICE_PROTOCOLS = frozenset((2, 3, 4))

T3_VERSION_PATTERN = re.compile(
    r"^(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)"
    r"(?:-(?:0|[1-9][0-9]*|[0-9]*[A-Za-z-][0-9A-Za-z-]*)"
    r"(?:\.(?:0|[1-9][0-9]*|[0-9]*[A-Za-z-][0-9A-Za-z-]*))*)?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?$"
)

T3_VERSION_EXECUTABLES = (
    ("t3",),
    ("node_modules", "t3", "dist", "bin.mjs"),
)


def has_t3_active_runtime_contract(value: object) -> bool:
    """Return whether a protocol can use the validated active-runtime fields."""

    return type(value) is int and value >= T3_MINIMUM_ACTIVE_SERVICE_PROTOCOL


def is_known_t3_service_protocol(value: object) -> bool:
    """Return whether the complete service-state semantics are known."""

    return type(value) is int and value in T3_KNOWN_SERVICE_PROTOCOLS


def is_t3_service_version(value: object) -> bool:
    """Return whether ``value`` is a valid SemVer version string."""

    return isinstance(value, str) and T3_VERSION_PATTERN.fullmatch(value) is not None


def is_t3_stable_service_version(value: object) -> bool:
    """Return whether ``value`` is a stable SemVer version without metadata."""

    if not isinstance(value, str) or not is_t3_service_version(value):
        return False
    return "-" not in value and "+" not in value


def read_t3_running_version(host: str, port: int) -> str | None:
    """Return the server version from its bounded loopback descriptor."""
    try:
        descriptor = read_loopback_json(
            host, port, "/.well-known/t3/environment", timeout=1, max_bytes=8192,
        )
    except ValueError:
        return None
    if not isinstance(descriptor, dict) or not isinstance(descriptor.get("environmentId"), str):
        return None
    version = descriptor.get("serverVersion")
    return version if isinstance(version, str) and len(version) <= 80 and is_t3_service_version(version) else None


def t3_version_binary(version_root: str) -> str | None:
    """Return the executable in one of the runtime layouts we understand."""

    for relative_path in T3_VERSION_EXECUTABLES:
        binary = os.path.join(version_root, *relative_path)
        if os.path.isfile(binary) and os.access(binary, os.X_OK):
            return binary
    return None


def t3_version_root(binary: str) -> str | None:
    """Return the version directory for an executable in a known layout."""

    for relative_path in T3_VERSION_EXECUTABLES:
        version_root = binary
        for _ in relative_path:
            version_root = os.path.dirname(version_root)
        expected = os.path.join(version_root, *relative_path)
        if (
            os.path.normpath(binary) == os.path.normpath(expected)
            and os.path.isdir(version_root)
        ):
            return version_root
    return None


def is_t3_standalone_binary(binary: str) -> bool:
    """Return whether the runtime embeds Node rather than using the host Node."""

    root = t3_version_root(binary)
    return root is not None and os.path.normpath(binary) == os.path.join(root, "t3")


def t3_native_probe_command(binary: str | None, node: str | None) -> list[str] | None:
    """Load node-pty using the same Node runtime that runs the selected T3 CLI."""

    if binary is None or (root := t3_version_root(binary)) is None:
        return None
    if is_t3_standalone_binary(binary):
        probe = os.path.join(os.path.dirname(__file__), "t3code_native_probe.cjs")
        validate_filesystem_path(probe, must_exist=True)
        # A SEA cannot run `-e`. Node's preload runs before its embedded entry
        # point and exits after the check, without starting another server.
        # Replace inherited Node options for this child only.
        return [
            "/usr/bin/env",
            f"NODE_OPTIONS=--require={json.dumps(probe, ensure_ascii=False)}",
            binary,
            "--version",
        ]
    if node is None or not os.path.isfile(node) or not os.access(node, os.X_OK):
        return None
    return [
        node,
        "-e",
        "require(process.argv[1])",
        os.path.join(root, "node_modules", "node-pty"),
    ]


def t3_service_environment_probe_command(
    binary: str | None, node: str | None, base_dir: str, host: str, port: int | None,
) -> list[str] | None:
    """Check bind overrides with Node's dotenv parser, returning no file values."""
    validate_filesystem_path(base_dir)
    script = os.path.join(os.path.dirname(__file__), "t3code_service_env_probe.cjs")
    validate_filesystem_path(script, must_exist=True)
    environment = [
        "/usr/bin/env",
        f"BASALTW_T3_ENV_FILE={os.path.join(base_dir, 'service.env')}",
        f"BASALTW_T3_EXPECTED_HOST={host}",
        f"BASALTW_T3_EXPECTED_PORT={port}",
    ]
    if binary is not None and is_t3_standalone_binary(binary):
        return [
            *environment,
            f"NODE_OPTIONS=--require={json.dumps(script, ensure_ascii=False)}",
            binary,
            "--version",
        ]
    if node is None or not os.path.isfile(node) or not os.access(node, os.X_OK):
        return None
    return [*environment, "NODE_OPTIONS=", node, script]


def inspect_t3_service_environment(
    home: str, probe: Callable[[str], CompletedProcess[str] | None],
) -> tuple[bool, str]:
    """Report only conflicting bind keys, or that the owner file could not be checked."""
    base_dir = os.path.join(home, ".t3")
    unavailable = "T3 service.env could not be inspected. Review its access and bind settings privately."
    try:
        os.lstat(os.path.join(base_dir, "service.env"))
    except FileNotFoundError:
        return True, ""
    except OSError:
        return False, unavailable
    try:
        result = probe(base_dir)
        payload = json.loads(result.stdout) if result is not None and result.returncode == 0 else None
        conflicts = payload.get("conflicts") if isinstance(payload, dict) else None
        if not isinstance(conflicts, list) or any(
            key not in ("T3CODE_HOST", "T3CODE_PORT") for key in conflicts
        ):
            return False, unavailable
    except (OSError, RuntimeError, ValueError, TypeError):
        return False, unavailable
    if conflicts:
        return False, (
            "T3 service.env overrides managed " + ", ".join(conflicts)
            + ". Reconcile those bind settings privately before an arranged service restart."
        )
    return True, ""

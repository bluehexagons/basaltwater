"""Redacted diagnostics for the managed service's T3 Connect link."""

from __future__ import annotations

from collections.abc import Callable
import os
import subprocess

from lib.atomic_io import parse_json
from lib.t3code_logs import relay_startup
from lib.t3code_runtime import is_t3_standalone_binary
from lib.types import JSONDict
from lib.validation import validate_filesystem_path


# T3 gives its live reachability check 30 seconds before returning an unchecked result.
_STATUS_TIMEOUT = 35
_REQUEST_TIMEOUT = 5
T3_CONNECT_PROBE_SECONDS = _STATUS_TIMEOUT + _REQUEST_TIMEOUT
_ENROLLMENT_STATES = ("pending", "approved", "linked", "cancelled", "rejected", "expired", "failed")
_RELAY_STATES = ("available", "missing", "unsupported")
_REACHABILITY_CAUSES = (
    "not_linked", "connector_not_running", "edge_unreachable", "origin_unreachable",
    "connector_not_ready", "no_connector", "dns_failed", "unexpected_response", "timeout",
)


def inspect_t3_connect(
    home: str,
    binary: str | None,
    node: str | None,
    run: Callable[..., subprocess.CompletedProcess[str]],
    environment: dict[str, str],
) -> JSONDict:
    """Observe the native link without returning addresses, codes, or raw output."""
    report: JSONDict = {"status": "unavailable"}
    if binary is None or not os.path.isabs(binary) or not os.path.isabs(home):
        return report
    cli = [binary]
    if not is_t3_standalone_binary(binary):
        if node is None or not os.path.isabs(node):
            return report
        cli.insert(0, node)

    base_dir = os.path.join(home, ".t3")
    try:
        for path in (*cli, base_dir):
            validate_filesystem_path(path)
    except ValueError:
        return report

    def read(*arguments: str, timeout: int) -> JSONDict:
        try:
            result = run(
                [*cli, "connect", *arguments, "--base-dir", base_dir, "--json"],
                timeout=timeout, environment=environment, cwd=home,
            )
            if result.returncode != 0 or not result.stdout or len(result.stdout) > 16 * 1024:
                return {}
            payload = parse_json(result.stdout)
            return payload if isinstance(payload, dict) else {}
        except (OSError, ValueError, subprocess.TimeoutExpired):
            return {}

    link = read("status", timeout=_STATUS_TIMEOUT)
    if any(type(link.get(field)) is not bool for field in ("desired", "linked", "revoked", "authenticated")):
        return report
    relay = link.get("relayClient")
    if isinstance(relay, dict) and relay.get("status") in _RELAY_STATES:
        report["relay_client"] = relay["status"]

    if link["revoked"]:
        report["status"] = "revoked"
    elif not link["linked"]:
        request = read("request", "status", timeout=_REQUEST_TIMEOUT)
        if request.get("status") in _ENROLLMENT_STATES:
            report["enrollment"] = request["status"]
        report["status"] = "unlinked" if link["desired"] or "enrollment" in report else "disabled"
    elif not link["desired"]:
        report["status"] = "disabled"
    elif not link["authenticated"]:
        report["status"] = "authorization_missing"
    elif link.get("linkMode") == "publish_only":
        report["status"] = "publish_only"
    elif link.get("linkMode") == "managed":
        reachability = link.get("reachability")
        if reachability is None:
            report["status"] = "unchecked"
        elif isinstance(reachability, dict) and reachability.get("status") in ("reachable", "unreachable"):
            report["status"] = reachability["status"]
            if report["status"] == "unreachable" and reachability.get("cause") in _REACHABILITY_CAUSES:
                report["cause"] = reachability["cause"]
            if report["status"] == "reachable" and (startup := relay_startup(home)):
                report["relay_startup"] = startup
    return report

"""Access presets for a managed network. Custom policies are never replaced.

Tailscale accepts overlay traffic ahead of UFW on Linux, so this native policy
decides which enrolled systems can reach each other.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile

from lib.atomic_io import parse_json, write_bytes_atomic
from lib.concurrency import resource_lock
from lib.headscale.admin import AdminError, NativeAdmin
from lib.headscale.client import native
from lib.headscale.server import health, regular_bytes, runtime_operation
from lib.remote_utils import run

PRESETS: dict[str, dict] = {
    # Every enrolled system can reach every other one.
    "shared": {"acls": [{"action": "accept", "src": ["*"], "dst": ["*:*"]}]},
    # Personal devices reach everything. Tagged machines can answer them but
    # start no connections, except DNS queries to the managed resolver.
    "personal": {
        "tagOwners": {"tag:dns": []},
        "acls": [
            {"action": "accept", "src": ["autogroup:member"], "dst": ["*:*"]},
            {"action": "accept", "src": ["*"], "dst": ["tag:dns:53"]},
        ],
    },
}


def render_policy(mode: str) -> bytes:
    if mode not in PRESETS:
        raise AdminError("Unknown access preset")
    return (json.dumps(PRESETS[mode], indent=2) + "\n").encode()


def access_mode(content: bytes) -> str:
    """Name an exact preset; anything else, including HuJSON comments, is custom."""
    try:
        policy = parse_json(content)
    except ValueError:
        return "custom"
    return next((name for name, preset in PRESETS.items() if policy == preset), "custom")


def _policy(admin: NativeAdmin) -> Path:
    path = admin.paths.etc / "policy.hujson"
    if admin.config.get("policy") != {"mode": "file", "path": str(path)}:
        raise AdminError("Managed file policy required")
    return path


def inspect_access(admin: NativeAdmin) -> dict:
    return {"mode": access_mode(regular_bytes(_policy(admin)))}


def _activate(admin: NativeAdmin) -> None:
    # A reload only logs a rejected policy. A restart proves the file is in use;
    # established peer connections continue while the control service returns.
    run(["systemctl", "restart", "headscale"], capture_output=True)
    health(admin.paths)


def set_access(admin: NativeAdmin, mode: str) -> dict:
    """Switch between presets after the native server validates the candidate.

    A custom policy is reported unchanged for the caller to explain.
    """
    content = render_policy(mode)
    with resource_lock("headscale-admin", str(admin.paths.private)):
        path = _policy(admin)
        previous = regular_bytes(path)
        current = access_mode(previous)
        if current in {"custom", mode}:
            return {"mode": current, "changed": False}
        info = path.stat()
        with tempfile.TemporaryDirectory(prefix=".policy-", dir=admin.paths.private) as staging:
            candidate = os.path.join(staging, "policy.hujson")
            write_bytes_atomic(candidate, content, mode=0o600)
            native(["/usr/bin/headscale", "policy", "check", "--file", candidate])
        with runtime_operation(admin.paths, "headscale-access"):
            try:
                write_bytes_atomic(str(path), content, mode=0o640, uid=0, gid=info.st_gid)
                _activate(admin)
            except BaseException:
                write_bytes_atomic(str(path), previous, mode=0o640, uid=0, gid=info.st_gid)
                _activate(admin)
                raise
        return {"mode": mode, "changed": True}

#!/usr/bin/env python3
"""Private root SSH adapter that carries network snapshots to and from a controller."""

from __future__ import annotations

import json
import os
import sys

if __name__ == "__main__" and not __package__:
    sys.path.insert(0, "/opt/basaltwater")

from lib.atomic_io import parse_json
from lib.headscale import certificate_issuer as issuer
from lib.headscale.admin import NativeAdmin
from lib.headscale.backup import RestoreRefused, export_snapshot, import_snapshot, pack, record_backup, unpack
from lib.headscale.config import validate_headscale_url
from lib.headscale.transport import MAX_BACKUP_BYTES
from lib.remote_utils import run


def restore_certificates(adapter: NativeAdmin, requests: dict[str, bytes]) -> int:
    """Register the machines that had certificates, then renew them in the background."""
    suffix = "." + adapter.config["dns"]["base_domain"]
    if not issuer.DIRECTORY.is_dir() or not all(name.endswith(suffix) for name in requests):
        return 0
    for name, content in requests.items():
        issuer.register(name, content.decode("ascii"))
    if requests:
        run(["systemctl", "start", "--no-block", "basaltwater-headscale-certificates.service"], capture_output=True)
    return len(requests)


def execute_request(payload: bytes) -> dict:
    try:
        if os.geteuid() != 0 or len(payload) > MAX_BACKUP_BYTES:
            raise ValueError()
        request = parse_json(payload.decode())
        if type(request) is not dict or set(request) != {"endpoint", "action", "files"}:
            raise ValueError()
        adapter = NativeAdmin()
        adapter.verify()
        if adapter.endpoint != validate_headscale_url(request["endpoint"]):
            raise ValueError("Explicit management endpoint mismatch")
        if request["action"] == "backup" and request["files"] is None:
            result = {"files": pack(export_snapshot()), "certificates": pack(issuer.saved_requests())}
        elif request["action"] == "certificates":
            result = {"registered": restore_certificates(adapter, unpack(request["files"]))}
        elif request["action"] == "confirm" and request["files"] is None:
            record_backup()
            result = {"recorded": True}
        elif request["action"] == "restore":
            try:
                import_snapshot(unpack(request["files"]))
                result = {"restored": True}
            except RestoreRefused as exc:
                result = {"restored": False, "reason": str(exc)}
        else:
            raise ValueError()
        return {"ok": True, "result": result}
    except Exception:
        return {"ok": False, "error": "Snapshot operation unconfirmed; inspect the server before retry"}


def main() -> int:
    # Native tools print progress; the response must stay the only output.
    response = os.dup(1)
    os.dup2(2, 1)
    result = execute_request(sys.stdin.buffer.read(MAX_BACKUP_BYTES + 1))
    with os.fdopen(response, "w") as stream:
        json.dump(result, stream)
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

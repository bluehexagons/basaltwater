#!/usr/bin/env python3
"""Keep the public Headscale address records on the current public IPv4."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import time

if __name__ == "__main__" and not __package__:
    sys.path.insert(0, "/opt/basaltwater")

from lib.atomic_io import read_json_file, write_json_atomic
from lib.headscale.public_dns import PublicDNSError, TokenRefused, parse_credentials, public_ipv4, reconcile_records
from lib.validators import validate_host

CREDENTIAL = "cloudflare"
# Between address changes, look at the records themselves this often.
REVIEW_SECONDS = 3600


def refresh(names: list[str], credentials: Path, state: Path, *, now: float) -> list[str]:
    if not names or not all(map(validate_host, names)):
        raise ValueError("Explicit public DNS names required")
    address = public_ipv4()
    try:
        previous = read_json_file(str(state))
    except (FileNotFoundError, ValueError):
        previous = None
    if (isinstance(previous, dict) and previous.get("address") == address and previous.get("names") == names
            and type(previous.get("reviewed")) in (int, float) and 0 <= now - previous["reviewed"] < REVIEW_SECONDS):
        os.utime(state)  # The server check reads this as the last success.
        return []
    changed = reconcile_records(parse_credentials(credentials.read_text()), names, address)
    write_json_atomic(str(state), {"address": address, "names": names, "reviewed": now}, mode=0o600)
    return changed


def main() -> int:
    try:
        changed = refresh(sys.argv[1:], Path(os.environ["CREDENTIALS_DIRECTORY"]) / CREDENTIAL,
                          Path(os.environ["STATE_DIRECTORY"]) / "state.json", now=time.time())
    except (KeyError, OSError, ValueError, PublicDNSError) as exc:
        print(f"Public DNS was not updated: {exc}", file=sys.stderr)
        if isinstance(exc, TokenRefused):
            print("If the token expired or was revoked, run basaltw credentials cloudflare DOMAIN on the controller, "
                  "then patch this server", file=sys.stderr)
        return 1
    if changed:
        print(json.dumps({"updated": changed}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

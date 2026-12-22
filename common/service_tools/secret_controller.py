#!/usr/bin/env python3
"""Relay the owner's secret store calls from a root shell to the local broker.

Reads one JSON call per line from standard input and answers each on its own
line, so values never appear in arguments. The broker accepts these only from root.
"""

from __future__ import annotations

import json
import os
import sys

if __name__ == "__main__" and not __package__:
    sys.path.insert(0, "/opt/basaltwater")

from lib.privilege_client import PrivilegeBrokerUnavailable, PrivilegeRequestRejected, exchange
from lib.privilege_policy import MAX_MESSAGE


def answer(raw: str) -> dict:
    try:
        message = json.loads(raw)
        return {"ok": True, "result": exchange({"action": "secrets", "call": message["call"], "arguments": message["arguments"],
                                                "actor": "controller"})}
    except PrivilegeRequestRejected as exc:
        return {"ok": False, "error": str(exc)}
    except PrivilegeBrokerUnavailable:
        return {"ok": False, "error": "The privilege broker is not running on this host"}
    except (OSError, ValueError, KeyError, TypeError):
        return {"ok": False, "error": "The broker did not confirm this call"}


def main() -> int:
    if os.geteuid() != 0:
        print(json.dumps({"ok": False, "error": "Root access is required"}), flush=True)
        return 1
    while raw := sys.stdin.readline(MAX_MESSAGE + 1):
        print(json.dumps(answer(raw), separators=(",", ":")), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

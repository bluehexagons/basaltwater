"""Serve one publicly trusted name beside an internal HTTPS server.

Public authorities do not certify LAN addresses and local host names, so those
keep the machine's own certificate.
"""

from __future__ import annotations

from collections.abc import Mapping
import re


def _set(server: str, directive: str, value: str) -> str:
    result, count = re.subn(rf"^(\s*){directive} [^;]+;$", lambda match: f"{match[1]}{directive} {value};", server, flags=re.M)
    if count != 1:
        raise ValueError(f"Expected one {directive} in the Nginx server")
    return result


def with_public_name(server: str, public: Mapping[str, str] | None) -> str:
    """Follow an Nginx server block with its twin for the public name.

    The original stays first, because it answers for every other name.
    """
    if public is None:
        return server
    current = re.search(r"^\s*server_name ([^;]+);$", server, re.M)
    names = [name for name in (current[1].split() if current else []) if name != public["name"]]
    twin = _set(server, "server_name", public["name"])
    twin = _set(_set(twin, "ssl_certificate", public["certificate"]), "ssl_certificate_key", public["certificate_key"])
    return _set(server, "server_name", " ".join(names or ["_"])) + twin

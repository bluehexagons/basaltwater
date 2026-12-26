"""Keep panel links on an address that the visitor can reach.

A machine answers at its LAN address, its host names and its Tailscale name. A
device away from the LAN may reach only the one it opened.
"""

from __future__ import annotations

from contextvars import ContextVar
from typing import Any
from urllib.parse import urlsplit

# Set once per request. Callers must treat the value as untrusted.
VISITED_HOST: ContextVar[str | None] = ContextVar("visited_host", default=None)
# A tunnel or a browser on the host opened these; other ports may not follow.
_LOOPBACK = frozenset({"localhost", "127.0.0.1", "::1"})


def on_host(url: str, host: str | None, manifest: dict[str, Any]) -> str:
    """Move a link to this machine to another of its own names."""
    if not host or host in _LOOPBACK or host not in (manifest.get("identities") or ()):
        return url
    parsed = urlsplit(url)
    authority = f"[{host}]" if ":" in host else host
    return parsed._replace(netloc=authority if parsed.port is None else f"{authority}:{parsed.port}").geturl()


def reachable_services(services: list[dict[str, Any]], manifest: dict[str, Any]) -> list[dict[str, Any]]:
    """Return the services with links on the visited address.

    Links to other machines and to ports that only the host itself can open stay as they are.
    """
    host = VISITED_HOST.get()
    ours = manifest.get("identities") or ()
    return [{**record, "url": on_host(record["url"], host, manifest)}
            if record.get("access_scope") != "host" and urlsplit(record["url"]).hostname in ours else record
            for record in services]

"""Enroll a panel CA for one webhook using an independently supplied file hash."""

from __future__ import annotations

import hashlib
import http.client
import ipaddress
import os
from pathlib import Path
import re
import ssl
from urllib.parse import urlsplit

from lib.atomic_io import read_json_file, write_json_atomic
from lib.validators import validate_host

CA_SUFFIX = ".ca-sha256="
_MAX_BYTES = 64 * 1024


class PanelTrustError(RuntimeError):
    """Safe diagnostic for notification logs and setup receipts."""


def validate_panel_pin(host: str, digest: str) -> None:
    if not re.fullmatch("[0-9a-f]{64}", digest):
        raise ValueError("Invalid panel CA file hash")
    if not validate_host(host):
        if "%" in host:
            raise ValueError("Invalid panel hostname")
        ipaddress.IPv6Address(host)


def pin_saved_panel(specs: list[list[str]] | None, host: str, digest: str) -> list[list[str]]:
    """Update exactly one saved panel link without exposing or retyping its token."""
    from common.web_panel_events import WEB_PANEL_NOTIFICATION_ENDPOINT
    from lib.notifications import validate_notification_args

    validate_panel_pin(host, digest)
    validate_notification_args(specs)
    result = list(specs or [])
    matches = []
    for index, (kind, target) in enumerate(result):
        if kind != "webhook":
            continue
        url = urlsplit(target.strip())
        if (url.scheme == "https" and url.hostname == host.lower()
                and url.path == WEB_PANEL_NOTIFICATION_ENDPOINT and not url.query and url.fragment):
            matches.append(index)
    if len(matches) != 1:
        raise ValueError("Expected exactly one saved HTTPS panel bearer link for the specified host")
    index = matches[0]
    link = result[index][1].strip().partition(CA_SUFFIX)[0]
    result[index] = ["webhook", link + CA_SUFFIX + digest]
    validate_notification_args(result)
    return result


def _cache_path(digest: str) -> Path:
    # Root setup provisions the public certificate for unprivileged jobs too.
    # Workstation users can enroll without write access to the shared cache.
    name = f"basaltwater-notification-ca-{digest}.json"
    shared = Path("/var/cache") / name
    if os.geteuid() == 0 or shared.exists():
        return shared
    return Path.home() / ".cache" / "basaltwater" / name


def _download(host: str) -> bytes:
    from lib.config import WEB_PANEL_CA_HTTP_PORT

    # No proxy, redirects, webhook path, query, event or Authorization header.
    connection = http.client.HTTPConnection(host, WEB_PANEL_CA_HTTP_PORT, timeout=10)
    try:
        connection.request("GET", "/basaltwater-ca.crt")
        with connection.getresponse() as response:
            if response.status != 200:
                raise PanelTrustError("Panel CA download failed")
            return response.read(_MAX_BYTES + 1)
    finally:
        connection.close()


def panel_context(host: str, digest: str) -> ssl.SSLContext:
    """Recheck cached bytes on every use and trust only this target's CA."""
    validate_panel_pin(host, digest)
    try:
        path = _cache_path(digest)
        downloaded = False
        try:
            pem = read_json_file(str(path), max_bytes=2 * _MAX_BYTES)
        except FileNotFoundError:
            downloaded = True
            data = _download(host)
        else:
            if not isinstance(pem, str):
                raise PanelTrustError("Invalid panel CA cache")
            data = pem.encode("ascii")
        if len(data) > _MAX_BYTES or hashlib.sha256(data).hexdigest() != digest:
            raise PanelTrustError("Panel CA file does not match the configured SHA-256")
        text = data.decode("ascii")
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.load_verify_locations(cadata=text)
        if downloaded:
            write_json_atomic(str(path), text, mode=0o644 if os.geteuid() == 0 else 0o600)
        return context
    except (OSError, ValueError, http.client.HTTPException) as exc:
        raise PanelTrustError("Could not load or save the verified panel CA") from exc

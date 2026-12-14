"""Enroll a panel CA for one webhook using a pin or LAN first use."""

from __future__ import annotations

import hashlib
import http.client
import ipaddress
import os
from pathlib import Path
import re
import ssl
import stat
from urllib.parse import urlsplit

from lib.atomic_io import read_json_file, write_json_atomic
from lib.concurrency import ResourceBusyError, ResourceLockSafetyError, resource_lock
from lib.setup_directories import directory_fd
from lib.validation import validate_network_ip
from lib.validators import validate_host

CA_SUFFIX = ".ca-sha256="
LAN_SUFFIX = ".ca-lan"
LAN_FIRST_USE = "lan-first-use"
_MAX_BYTES = 64 * 1024
_LAN_RANGES = tuple(ipaddress.ip_network(value) for value in (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7",
))
_SHARED_TRUST_DIRECTORY = Path("/etc/basaltwater/notification-trust")


class PanelTrustError(RuntimeError):
    """Safe diagnostic for notification logs and setup receipts."""


def validate_panel_pin(host: str, digest: str) -> None:
    if not re.fullmatch("[0-9a-f]{64}", digest):
        raise ValueError("Invalid panel CA file hash")
    if not validate_host(host):
        if "%" in host:
            raise ValueError("Invalid panel hostname")
        ipaddress.IPv6Address(host)


def split_panel_fragment(fragment: str) -> tuple[str, str | None]:
    if fragment.endswith(LAN_SUFFIX):
        return fragment.removesuffix(LAN_SUFFIX), LAN_FIRST_USE
    token, separator, digest = fragment.partition(CA_SUFFIX)
    return token, digest if separator else None


def validate_lan_panel(url: str) -> None:
    from common.web_panel_events import WEB_PANEL_NOTIFICATION_ENDPOINT

    parsed = urlsplit(url)
    if (parsed.scheme != "https" or not parsed.hostname or "%" in parsed.hostname or parsed.query
            or parsed.path != WEB_PANEL_NOTIFICATION_ENDPOINT):
        raise ValueError("LAN CA enrollment requires an HTTPS panel ingest URL")
    address = ipaddress.ip_address(validate_network_ip(parsed.hostname, "LAN panel IP"))
    if not any(address in network for network in _LAN_RANGES):
        raise ValueError("LAN CA enrollment requires a private literal IP address")


def pin_saved_panel(specs: list[list[str]] | None, host: str, digest: str) -> list[list[str]]:
    """Update exactly one saved panel link without exposing or retyping its token."""
    from lib.notifications import is_panel_link, validate_notification_args

    validate_panel_pin(host, digest)
    validate_notification_args(specs)
    result = list(specs or [])
    matches = []
    for index, (kind, target) in enumerate(result):
        if kind not in ("webhook", "web-panel") or not is_panel_link(target.strip()):
            continue
        url = urlsplit(target.strip())
        if url.hostname == host.lower():
            matches.append(index)
    if len(matches) != 1:
        raise ValueError("Expected exactly one saved HTTPS panel bearer link for the specified host")
    index = matches[0]
    url = urlsplit(result[index][1].strip())
    token, _ = split_panel_fragment(url.fragment)
    result[index] = ["webhook", url._replace(fragment=token + CA_SUFFIX + digest).geturl()]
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


def _context(pem: str) -> ssl.SSLContext:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_verify_locations(cadata=pem)
    return context


def _lan_pin_path(host: str, port: int) -> tuple[Path, int]:
    origin = f"{ipaddress.ip_address(host)}/{port}"
    name = hashlib.sha256(origin.encode("ascii")).hexdigest() + ".json"
    shared = _SHARED_TRUST_DIRECTORY / name
    uid = os.geteuid()
    if uid == 0 or os.path.lexists(shared):
        return shared, 0
    return Path.home() / ".local" / "state" / "basaltwater" / "notification-trust" / name, uid


def _check_lan_pin_parents(path: Path, owner: int) -> None:
    for parent in reversed(path.parents):
        try:
            info = parent.lstat()
        except FileNotFoundError:
            break
        # A root-owned sticky parent also protects entries owned by this
        # account from being replaced by other unprivileged accounts.
        sticky_root = info.st_uid == 0 and info.st_mode & stat.S_ISVTX
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid not in (0, owner)
                or (info.st_mode & 0o022 and not sticky_root)):
            raise PanelTrustError("Unsafe parent for LAN panel trust")


def _read_lan_pin(path: Path, owner: int) -> ssl.SSLContext:
    with directory_fd(str(path.parent)) as directory:
        parent = os.fstat(directory)
        info = os.stat(path.name, dir_fd=directory, follow_symlinks=False)
        if (parent.st_uid != owner or parent.st_mode & 0o022
                or not stat.S_ISREG(info.st_mode) or info.st_uid != owner or info.st_mode & 0o022):
            raise PanelTrustError("Unsafe LAN panel trust record")
        record = read_json_file(path.name, dir_fd=directory, max_bytes=2 * _MAX_BYTES)
    if not isinstance(record, dict):
        raise PanelTrustError("Invalid LAN panel trust record")
    pem = record.get("certificate")
    if not isinstance(pem, str) or hashlib.sha256(pem.encode("ascii")).hexdigest() != record.get("sha256"):
        raise PanelTrustError("LAN panel trust record does not match its recorded SHA-256")
    return _context(pem)


def lan_panel_context(url: str, *, enroll: bool, automatic: bool = False) -> ssl.SSLContext | None:
    """Prefer existing pins. Auto-detected links can also use system trust."""
    validate_lan_panel(url)
    parsed = urlsplit(url)
    host = parsed.hostname
    assert host is not None
    port = parsed.port or 443
    path, owner = _lan_pin_path(host, port)
    try:
        _check_lan_pin_parents(path, owner)
        try:
            return _read_lan_pin(path, owner)
        except FileNotFoundError:
            if automatic and not enroll:
                return None
            if not enroll or owner != os.geteuid():
                raise PanelTrustError("LAN panel CA needs enrollment during setup") from None
        with resource_lock("notification-trust", str(path)):
            try:
                return _read_lan_pin(path, owner)
            except FileNotFoundError:
                pass
            if automatic:
                # Avoid enrolling an unauthenticated CA for a working endpoint.
                # This handshake carries neither a bearer token nor an event.
                system = ssl.create_default_context()
                peer = http.client.HTTPSConnection(host, port, context=system, timeout=10)
                try:
                    peer.connect()
                    return system
                except ssl.SSLCertVerificationError as exc:
                    # Only an unknown issuer or self-signed chain warrants
                    # enrollment. Never try to fix an expired or mismatched leaf.
                    if getattr(exc, "verify_code", None) not in {18, 19, 20, 21}:
                        raise
                finally:
                    peer.close()
            data = _download(host)
            if len(data) > _MAX_BYTES:
                raise PanelTrustError("LAN panel CA file is too large")
            pem = data.decode("ascii")
            context = _context(pem)
            # Verify the selected address with the downloaded CA before
            # recording it. No application request or token is sent here.
            peer = http.client.HTTPSConnection(host, port, context=context, timeout=10)
            try:
                peer.connect()
            finally:
                peer.close()
            mode = 0o755 if owner == 0 else 0o700
            with directory_fd(str(path.parent), create=True, mode=mode, exact_create_mode=owner == 0) as directory:
                parent = os.fstat(directory)
                if parent.st_uid != owner or parent.st_mode & 0o022:
                    raise PanelTrustError("Unsafe LAN panel trust directory")
                write_json_atomic(
                    str(path), {"certificate": pem, "sha256": hashlib.sha256(data).hexdigest()},
                    mode=0o644 if owner == 0 else 0o600,
                )
            return context
    except (OSError, ValueError, http.client.HTTPException, ResourceBusyError, ResourceLockSafetyError) as exc:
        raise PanelTrustError("Could not load or enroll the LAN panel CA") from exc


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
        context = _context(text)
        if downloaded:
            write_json_atomic(str(path), text, mode=0o644 if os.geteuid() == 0 else 0o600)
        return context
    except (OSError, ValueError, http.client.HTTPException) as exc:
        raise PanelTrustError("Could not load or save the verified panel CA") from exc

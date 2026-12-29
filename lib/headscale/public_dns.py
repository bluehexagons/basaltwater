"""Cloudflare address records for the public Headscale names on a changing IPv4.

Only the exact control and join names are managed. A record that Basaltwater did
not create is adopted when it already holds the current address; otherwise it is
left alone and reported.
"""

from __future__ import annotations

from collections.abc import Sequence
from http.client import HTTPException
import ipaddress
import json
import re
from typing import TYPE_CHECKING, Any
import urllib.error
import urllib.parse
import urllib.request

from lib.atomic_io import parse_json
from lib.local_http import open_direct
from lib.validators import validate_host

if TYPE_CHECKING:
    from lib.config import SetupConfig

API = "https://api.cloudflare.com/client/v4"
# A literal IPv4 address, so the answer is the IPv4 address devices must reach.
ADDRESS_SOURCE = "https://1.1.1.1/cdn-cgi/trace"
COMMENT = "Managed by Basaltwater Headscale hosting"
CREDENTIALS_NAME = "cloudflare.ini"
CREDENTIAL_KEY = "dns_cloudflare_api_token"  # Certbot's Cloudflare plugin reads the same file.
RECORD_TTL = 60
MAX_RESPONSE = 1024 * 1024
TIMEOUT = 20


class PublicDNSError(RuntimeError):
    """A safe message; the token never appears in it."""


class TokenRefused(PublicDNSError):
    """Cloudflare answered, but did not permit the request."""


def validate_token(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{20,255}", value):
        raise ValueError("Expected one Cloudflare API token and nothing else")
    return value


def render_credentials(token: str) -> str:
    return f"{CREDENTIAL_KEY} = {validate_token(token)}\n"


def parse_credentials(content: str) -> str:
    key, separator, value = content.strip().partition("=")
    if not separator or key.strip() != CREDENTIAL_KEY:
        raise ValueError("Invalid stored DNS credentials")
    return validate_token(value.strip())


def public_names(config: SetupConfig) -> list[str]:
    return [name for name in (config.headscale_domain, config.headscale_onboarding_domain) if name]


def _request(token: str, method: str, path: str, body: dict | None = None) -> dict[str, Any]:
    request = urllib.request.Request(
        API + path, method=method, data=None if body is None else json.dumps(body).encode(),
        headers={"Authorization": "Bearer " + validate_token(token), "Content-Type": "application/json"},
    )
    try:
        try:
            with open_direct(request, timeout=TIMEOUT) as response:
                content = response.read(MAX_RESPONSE + 1)
        except urllib.error.HTTPError as error:
            with error:
                content = error.read(MAX_RESPONSE + 1)
    except (OSError, HTTPException):
        raise PublicDNSError("Cloudflare could not be reached; check outgoing HTTPS and DNS") from None
    try:
        document = parse_json(content) if len(content) <= MAX_RESPONSE else None
    except ValueError:
        document = None
    if not isinstance(document, dict) or not isinstance(document.get("success"), bool):
        raise PublicDNSError("Cloudflare returned an unexpected response")
    if not document["success"]:
        raise TokenRefused(f"Cloudflare refused the request: {_reason(document.get('errors'))}")
    return document


def _reason(errors: object) -> str:
    for error in errors if isinstance(errors, list) else []:
        if isinstance(error, dict) and isinstance(error.get("message"), str):
            message = "".join(c for c in error["message"] if c.isprintable())[:200]
            return f"{message} (code {error['code']})" if type(error.get("code")) is int else message
    return "no reason given"


def _identifier(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{32}", value):
        raise PublicDNSError("Cloudflare returned an unexpected response")
    return value


def _listed(document: dict[str, Any]) -> list[dict]:
    result = document.get("result")
    if not isinstance(result, list) or not all(isinstance(item, dict) for item in result):
        raise PublicDNSError("Cloudflare returned an unexpected response")
    return result


def locate_zone(token: str, name: str) -> tuple[str, str]:
    """Return the ID and name of the closest parent zone this token can use."""
    if not validate_host(name):
        raise ValueError("Invalid public DNS name")
    labels = name.split(".")
    for start in range(len(labels) - 1):
        candidate = ".".join(labels[start:])
        zones = _listed(_request(token, "GET", "/zones?" + urllib.parse.urlencode({"name": candidate, "per_page": 1})))
        for zone in zones:
            if zone.get("name") == candidate:
                return _identifier(zone.get("id")), candidate
    raise TokenRefused(f"This token cannot edit a Cloudflare zone for {name}")


def find_zone(token: str, name: str) -> str:
    return locate_zone(token, name)[0]


def count_zones(token: str) -> int:
    """How many zones this token reaches, to notice one that was not limited."""
    document = _request(token, "GET", "/zones?per_page=1")
    records = _listed(document)
    info = document.get("result_info")
    total = info.get("total_count") if isinstance(info, dict) else None
    if type(total) is not int or total < 1 or len(records) != 1:
        raise PublicDNSError("Cloudflare returned an unexpected response")
    return total


def _address_record(token: str, zone: str, name: str) -> dict | None:
    """Return the one address record, refusing shapes that would hide it."""
    document = _request(token, "GET", f"/zones/{zone}/dns_records?" + urllib.parse.urlencode({"name": name, "per_page": 100}))
    records = _listed(document)
    total = (document.get("result_info") or {}).get("total_count", len(records))
    if type(total) is not int or total > len(records):
        raise PublicDNSError(f"Too many DNS records to review for {name}")
    records = [record for record in records if record.get("name") == name]
    if any(record.get("type") == "CNAME" for record in records):
        raise PublicDNSError(f"{name} is a CNAME record; delete it so Basaltwater can manage its address")
    if any(record.get("type") == "AAAA" for record in records):
        print(f"  ⚠ {name} also has an IPv6 (AAAA) record; delete it unless that address reaches this server")
    addresses = [record for record in records if record.get("type") == "A"]
    if len(addresses) > 1:
        raise PublicDNSError(f"{name} has several IPv4 addresses; leave at most one")
    return addresses[0] if addresses else None


def check_access(token: str, names: Sequence[str]) -> None:
    """Confirm the token reads each zone and no record shape blocks management."""
    for name in names:
        _address_record(token, find_zone(token, name), name)


def reconcile_records(token: str, names: Sequence[str], address: str) -> list[str]:
    """Point each name at this address without a proxy; return the changed names."""
    changed = []
    for name in names:
        zone = find_zone(token, name)
        record = _address_record(token, zone, name)
        desired = {"type": "A", "name": name, "content": address, "ttl": RECORD_TTL,
                   "proxied": False, "comment": COMMENT}
        if record is None:
            result = _request(token, "POST", f"/zones/{zone}/dns_records", desired)
        else:
            if record.get("comment") != COMMENT and record.get("content") != address:
                raise PublicDNSError(
                    f"{name} already points to another address and was not created by Basaltwater; "
                    "delete that record to let Basaltwater manage it")
            if all(record.get(key) == desired[key] for key in ("content", "proxied", "comment")):
                continue
            result = _request(token, "PATCH", f"/zones/{zone}/dns_records/{_identifier(record.get('id'))}", desired)
        published = result.get("result")
        if not isinstance(published, dict) or any(published.get(key) != desired[key] for key in ("name", "content", "proxied")):
            raise PublicDNSError(f"Cloudflare did not confirm the address record for {name}")
        changed.append(name)
    return changed


def public_ipv4() -> str:
    """Ask Cloudflare which IPv4 address this server's traffic comes from."""
    try:
        with open_direct(ADDRESS_SOURCE, timeout=TIMEOUT) as response:
            content = response.read(65537)
    except (OSError, HTTPException):
        raise PublicDNSError("The public IPv4 address could not be looked up; check outgoing HTTPS") from None
    values = [line[3:] for line in content[:65536].decode("ascii", "replace").splitlines() if line.startswith("ip=")]
    try:
        address = ipaddress.IPv4Address(values[0]) if len(values) == 1 else None
    except ValueError:
        address = None
    if address is None or not address.is_global:
        raise PublicDNSError("The public IPv4 address could not be determined")
    return str(address)

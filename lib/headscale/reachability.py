"""Check from the controller whether devices can reach a Headscale server.

The controller usually shares the server's LAN, so each failed public path is
also tried directly. That separates a router or DNS problem from a server one.
Only a device on another network can prove access from outside.
"""

from __future__ import annotations

from dataclasses import dataclass
import http.client
import os
import socket
import ssl
import struct
from urllib.parse import urlsplit
import zlib

TIMEOUT = 5
STUN_PORT = 3478
_STUN_COOKIE = struct.pack(">I", 0x2112A442)


@dataclass(frozen=True)
class Check:
    ok: bool
    message: str


def _addresses(name: str) -> list[str]:
    try:
        return sorted({str(entry[4][0]) for entry in socket.getaddrinfo(name, 443, type=socket.SOCK_STREAM)})
    except OSError:
        return []


def _https_ok(name: str, address: str, path: str) -> bool:
    """Request one path at this address, verifying the certificate for the name."""
    try:
        with socket.create_connection((address, 443), timeout=TIMEOUT) as raw, \
                ssl.create_default_context().wrap_socket(raw, server_hostname=name) as stream:
            connection = http.client.HTTPSConnection(name, timeout=TIMEOUT)
            connection.sock = stream
            connection.request("GET", path)
            return connection.getresponse().status == 200
    except (OSError, http.client.HTTPException):
        return False


def _stun_request(transaction: bytes) -> bytes:
    # Tailscale's STUN server answers only requests that carry its client name.
    software = struct.pack(">HH", 0x8022, 8) + b"tailnode"
    head = struct.pack(">HH", 1, len(software) + 8) + _STUN_COOKIE + transaction + software
    return head + struct.pack(">HHI", 0x8028, 4, zlib.crc32(head) ^ 0x5354554E)


def stun_answers(address: str) -> bool:
    family = socket.AF_INET6 if ":" in address else socket.AF_INET
    transaction = os.urandom(12)
    try:
        with socket.socket(family, socket.SOCK_DGRAM) as stream:
            stream.settimeout(2)
            for _attempt in range(2):
                stream.sendto(_stun_request(transaction), (address, STUN_PORT))
                try:
                    reply = stream.recv(2048)
                except TimeoutError:
                    continue
                return reply[:2] == b"\x01\x01" and reply[4:20] == _STUN_COOKIE + transaction
    except OSError:
        pass
    return False


def check_reachability(endpoint: str, onboarding_url: str | None, server: str) -> list[Check]:
    """Report each public name and the relay as seen from this controller."""
    results = []
    control = urlsplit(endpoint).hostname or ""
    pages = [(control, "/health")]
    if onboarding_url:
        pages.append((urlsplit(onboarding_url).hostname or "", "/"))
    for name, path in pages:
        addresses = _addresses(name)
        if addresses and any(_https_ok(name, address, path) for address in addresses):
            results.append(Check(True, f"{name} answers over HTTPS at {', '.join(addresses)}"))
        elif not _https_ok(name, server, path):
            results.append(Check(False, f"{name} does not answer over HTTPS on the server itself; check its setup output"))
        elif not addresses:
            results.append(Check(False, (
                f"{name} works on the server but does not resolve here: add a DNS record for your public address, "
                "or wait a few minutes if setup just created it")))
        else:
            results.append(Check(False, (
                f"{name} works on the server but not at {', '.join(addresses)}: forward TCP 443 to {server}. "
                "If it is forwarded, your router lacks NAT loopback; resolve this name to "
                f"{server} in the router's DNS")))
    if any(stun_answers(address) for address in _addresses(control)):
        results.append(Check(True, "The relay answers on UDP 3478"))
    elif stun_answers(server):
        results.append(Check(False, f"The relay works on the server only: forward UDP 3478 to {server}, or resolve {control} to it on the LAN"))
    else:
        results.append(Check(False, "The relay does not answer on UDP 3478; check the server's setup output"))
    return results

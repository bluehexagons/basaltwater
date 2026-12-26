"""A publicly trusted certificate for this machine's MagicDNS name.

The machine keeps its private key and sends one certificate request. The control
server holds the DNS token, so it obtains and renews the certificate and publishes
it. Certificates are public information, so collecting one needs no credential.
"""

from __future__ import annotations

import base64
import binascii
from dataclasses import dataclass
import os
from http.client import HTTPException
from pathlib import Path
import re
import shutil
import ssl
import tempfile
import time

from lib.atomic_io import rename_path_durable, write_bytes_atomic
from lib.headscale import client
from lib.headscale.server import PUBLISHED_PATH, private_directory, regular_bytes
from lib.local_http import open_direct
from lib.remote_utils import run
from lib.validators import validate_host

ROOT = Path("/var/lib/basaltwater/tailscale/certificate")
MAX_CHAIN_BYTES = 64 * 1024
MAX_REQUEST_BYTES = 4096
# An uncompressed P-256 public key: this algorithm header, then the 64-byte point.
_P256_KEY = bytes.fromhex("3059301306072a8648ce3d020106082a8648ce3d03010703420004")
_EXTENSION_REQUEST = bytes.fromhex("06092a864886f70d01090e")
_SUBJECT_ALT_NAME = bytes.fromhex("0603551d11")


@dataclass(frozen=True)
class Certificate:
    names: frozenset[str]
    public_key: str
    starts: float
    ends: float

    def left(self, now: float) -> float:
        """The share of its lifetime that remains."""
        return (self.ends - now) / (self.ends - self.starts)

    def due(self, now: float) -> bool:
        """Renew with a third of the lifetime left, whatever that lifetime is."""
        return self.left(now) < 1 / 3


def _der(tag: int, *parts: bytes) -> bytes:
    content = b"".join(parts)
    size = len(content)
    if size < 128:
        return bytes((tag, size)) + content
    length = size.to_bytes((size.bit_length() + 7) // 8, "big")
    return bytes((tag, 0x80 | len(length))) + length + content


def request_is_for(request: str, name: str) -> bool:
    """Whether this request asks for exactly one name and nothing else.

    The control server's token can prove every name in the zone, so a machine
    must not be able to slip a second one in. Comparing the encoded request with
    the only accepted form leaves nothing to a parser. The issuer checks the
    signature.
    """
    match = re.fullmatch(r"-----BEGIN CERTIFICATE REQUEST-----\n([A-Za-z0-9+/=\n]+)-----END CERTIFICATE REQUEST-----\n?", request)
    if match is None or len(request) > MAX_REQUEST_BYTES or not validate_host(name) or not name.isascii():
        return False
    try:
        content = base64.b64decode(match[1].replace("\n", ""), validate=True)
    except binascii.Error:
        return False
    start = content.find(_P256_KEY)
    key = content[start:start + len(_P256_KEY) + 64] if start >= 0 else b""
    names = _der(0x30, _der(0x82, name.encode("ascii")))
    extensions = _der(0x30, _der(0x30, _SUBJECT_ALT_NAME, _der(0x04, names)))
    subject = _der(0x30)
    expected = _der(0x30, _der(0x02, b"\0"), subject, key, _der(0xA0, _der(0x30, _EXTENSION_REQUEST, _der(0x31, extensions))))
    signed = content[content.find(expected):] if expected in content else b""
    return bool(signed) and content == _der(0x30, signed)


def _openssl(*arguments: str) -> str | None:
    result = run(["openssl", *arguments], check=False, capture_output=True, timeout=30)
    return result.stdout if result.returncode == 0 else None


def _public_key(text: str | None) -> str:
    match = re.search(r"-----BEGIN PUBLIC KEY-----\n.+?-----END PUBLIC KEY-----", text or "", re.S)
    return match[0] if match else ""


def request_key(path: Path) -> str:
    return _public_key(_openssl("req", "-noout", "-pubkey", "-in", str(path)))


def read_certificate(path: Path) -> Certificate | None:
    """Read the first certificate of a chain; None when it is missing or damaged."""
    if not path.is_file():
        return None
    text = _openssl("x509", "-noout", "-pubkey", "-dates", "-ext", "subjectAltName", "-in", str(path)) or ""
    dates = dict(re.findall(r"^(notBefore|notAfter)=(.+)$", text, re.M))
    names = re.search(r"Subject Alternative Name:.*\n\s+(.+)", text)
    if len(dates) != 2 or names is None or not _public_key(text):
        return None
    starts, ends = (ssl.cert_time_to_seconds(dates[name]) for name in ("notBefore", "notAfter"))
    return Certificate(frozenset(entry.strip().removeprefix("DNS:") for entry in names[1].split(",")),
                       _public_key(text), starts, ends) if ends > starts else None


def accept_chain(path: Path, name: str, public_key: str) -> Certificate:
    """Return the certificate if devices would accept it for this name and key."""
    chain = regular_bytes(path)
    if (len(chain) > MAX_CHAIN_BYTES
            or not re.fullmatch(rb"(?:-----BEGIN CERTIFICATE-----\n[A-Za-z0-9+/=\n]+-----END CERTIFICATE-----\n+)+", chain)):
        raise ValueError("The issued certificate is not readable")
    certificate = read_certificate(path)
    if certificate is None or certificate.names != {name} or not public_key or certificate.public_key != public_key:
        raise ValueError("The issued certificate belongs to another machine")
    if _openssl("verify", "-purpose", "sslserver", "-untrusted", str(path), str(path)) is None:
        raise ValueError("The issued certificate is not publicly trusted")
    return certificate


def _paths(name: str) -> tuple[Path, Path, Path]:
    if not validate_host(name):
        raise ValueError("Invalid MagicDNS name")
    directory = ROOT / name
    return directory / "server.key", directory / "request.csr", directory / "fullchain.pem"


def prepare(name: str) -> str:
    """Return this machine's certificate request, creating its key only once."""
    _key, request, _chain = _paths(name)
    if request.is_file():
        content = regular_bytes(request).decode("ascii", "replace")
        if request_is_for(content, name):
            return content
    private_directory(ROOT)
    with tempfile.TemporaryDirectory(prefix=".new-", dir=ROOT) as temporary:
        staging = Path(temporary) / "certificate"
        staging.mkdir(mode=0o700)
        settings = Path(temporary) / "request.cnf"
        settings.write_text(f"[req]\ndistinguished_name=dn\nreq_extensions=ext\nprompt=no\n[dn]\n[ext]\nsubjectAltName=DNS:{name}\n")
        created = _openssl("req", "-new", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes", "-sha256",
                           "-subj", "/", "-config", str(settings), "-keyout", str(staging / "server.key"),
                           "-out", str(staging / "request.csr"))
        content = (staging / "request.csr").read_text(encoding="ascii") if created is not None else ""
        if not request_is_for(content, name):
            raise RuntimeError("The certificate request could not be created")
        for path in staging.iterdir():
            path.chmod(0o600)
        shutil.rmtree(ROOT / name, ignore_errors=True)
        rename_path_durable(str(staging), str(ROOT / name))
    return content


def install(name: str, chain: str, *, now: float | None = None) -> bool:
    """Store a newer certificate and serve it; return whether it changed."""
    key, _request, current = _paths(name)
    public_key = _public_key(_openssl("pkey", "-pubout", "-in", str(key)))
    with tempfile.TemporaryDirectory(prefix=".chain-", dir=ROOT) as temporary:
        staged = Path(temporary) / "fullchain.pem"
        write_bytes_atomic(str(staged), chain.encode("ascii"), mode=0o600)
        received = accept_chain(staged, name, public_key)
        stored = read_certificate(current)
        if stored is not None and stored.public_key == public_key and stored.ends >= received.ends:
            return False
        if received.ends <= (time.time() if now is None else now):
            raise ValueError("The issued certificate has expired")
        write_bytes_atomic(str(current), regular_bytes(staged), mode=0o600)
    if run(["systemctl", "is-active", "--quiet", "nginx"], check=False).returncode == 0:
        run(["nginx", "-t"], capture_output=True)
        run(["systemctl", "reload", "nginx"])
    return True


def withdraw(name: str) -> None:
    """Stop using a certificate that the control server no longer renews.

    The files stay until the next request, because Nginx may still name them.
    """
    _paths(name)[1].unlink(missing_ok=True)


def installed() -> dict[str, str] | None:
    """What Nginx needs to serve this machine's MagicDNS name.

    An expired certificate still counts, so that its late renewal is served at once.
    """
    name = client.magic_dns_name()
    if name is None:
        return None
    key, request, chain = _paths(name)
    certificate = read_certificate(chain) if request.is_file() else None
    if (certificate is None or certificate.names != {name}
            or certificate.public_key != _public_key(_openssl("pkey", "-pubout", "-in", str(key)))):
        return None
    return {"name": name, "certificate": str(chain), "certificate_key": str(key)}


def collect(*, now: float) -> str:
    """Fetch a renewed certificate; raise only once the current one needs it."""
    public, binding = installed(), client.read_binding()
    if public is None or binding is None:
        return "This machine has no public certificate to renew"
    name, current = public["name"], read_certificate(Path(public["certificate"]))
    try:
        with open_direct(binding["url"] + PUBLISHED_PATH + name + ".pem", timeout=30) as response:
            chain = response.read(MAX_CHAIN_BYTES + 1)
        changed = install(name, chain.decode("ascii"), now=now)
    except (OSError, HTTPException, UnicodeError, ValueError) as exc:
        if current is None or current.due(now):
            raise RuntimeError(f"No renewed certificate for {name}: {exc}") from None
        return f"The control server offered no certificate; the current one lasts {int((current.ends - now) // 86400)} days"
    return f"Certificate for {name} " + ("renewed" if changed else "current")

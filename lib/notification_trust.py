"""Enroll a panel CA for one webhook and verify default self-signed receivers."""

from __future__ import annotations

import base64
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import http.client
import ipaddress
import os
from pathlib import Path
import re
import socket
import ssl
import stat
import subprocess
import time
from typing import Any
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
_MAX_OBSERVED_BYTES = 256 * 1024
_MAX_OBSERVED_ORIGINS = 256
_EXPIRING_SOON_SECONDS = 14 * 86400
# OpenSSL x509_vfy.h. Python exposes verify_flags but has no named flag
# for checking the signature on a self-signed trust anchor.
_X509_V_FLAG_CHECK_SS_SIGNATURE = 0x4000
_LAN_RANGES = tuple(ipaddress.ip_network(value) for value in (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7",
))
_PRIVATE_OR_LOCAL_NETWORKS = tuple(ipaddress.ip_network(value) for value in (
    "10.0.0.0/8",
    "100.64.0.0/10",
    "127.0.0.0/8",
    "169.254.0.0/16",
    "172.16.0.0/12",
    "192.168.0.0/16",
    "::1/128",
    "fc00::/7",
    "fe80::/10",
))
_LOCAL_HOST_SUFFIXES = (".local", ".lan", ".home.arpa", ".internal", ".localdomain")
_SHARED_TRUST_DIRECTORY = Path("/etc/basaltwater/notification-trust")
SELF_SIGNED_VERIFY_CODES = frozenset({18, 19})
_UNTRUSTED_ISSUER_VERIFY_CODES = frozenset({18, 19, 20, 21})
_VERIFY_CODE_MESSAGES: dict[int, str] = {
    7: "certificate signature verification failed",
    9: "certificate is not yet valid",
    10: "certificate has expired",
    18: "self-signed certificate",
    19: "self-signed certificate in certificate chain",
    20: "unable to get local issuer certificate",
    21: "unable to verify the first certificate",
    23: "certificate has been revoked",
    24: "invalid CA certificate",
    26: "unsuitable certificate purpose",
    62: "hostname mismatch",
    64: "IP address mismatch",
}


class PanelTrustError(RuntimeError):
    """Safe diagnostic for notification logs and setup receipts."""

    def __init__(self, message: str, *, guidance: str | None = None) -> None:
        super().__init__(message)
        self.guidance = guidance


@dataclass(frozen=True)
class SelfSignedWarning:
    """One suspicious but non-blocking finding on an accepted self-signed cert."""

    summary: str
    guidance: str


@dataclass(frozen=True)
class SelfSignedTrustResult:
    """Verified self-signed TLS context plus fingerprint and any warnings."""

    context: ssl.SSLContext
    fingerprint: str
    not_after: str | None
    warnings: tuple[SelfSignedWarning, ...] = ()


class SelfSignedTrustError(RuntimeError):
    """Raised when a self-signed certificate fails minimal sanity checks."""

    def __init__(self, message: str, *, guidance: str, verify_code: int | None = None) -> None:
        super().__init__(message)
        self.guidance = guidance
        self.verify_code = verify_code


def describe_cert_verification_error(exc: ssl.SSLCertVerificationError) -> str:
    """Return a secret-safe description for an OpenSSL verification error."""
    code = getattr(exc, "verify_code", None)
    if isinstance(code, int) and code in _VERIFY_CODE_MESSAGES:
        return _VERIFY_CODE_MESSAGES[code]
    return "untrusted or invalid certificate"


def _safe_os_error(exc: BaseException) -> str:
    if isinstance(exc, OSError) and exc.strerror:
        return f"{type(exc).__name__}: {exc.strerror}"
    return type(exc).__name__


def _is_private_or_local_host(host: str) -> bool:
    """Return whether host refers to a private, loopback, or local-network address."""
    normalized = host.strip().strip("[]").lower().rstrip(".")
    try:
        address = ipaddress.ip_address(normalized)
    except ValueError:
        if normalized == "localhost" or "." not in normalized:
            return True
        return normalized.endswith(_LOCAL_HOST_SUFFIXES)
    return any(address in network for network in _PRIVATE_OR_LOCAL_NETWORKS)


def _clean_cert_text(value: str, limit: int = 128) -> str:
    cleaned = "".join(ch for ch in value.strip() if 32 <= ord(ch) < 127)
    return cleaned[:limit]


def _extract_cn(dn_line: str) -> str | None:
    match = re.search(r"(?:^|[,/])\s*CN\s*=\s*([^,/]+)", dn_line)
    if not match:
        return None
    cn = _clean_cert_text(match.group(1))
    return cn or None


def _inspect_der_metadata(der: bytes) -> dict[str, Any]:
    """Best-effort offline metadata extraction from DER for error context."""
    try:
        completed = subprocess.run(
            ["openssl", "x509", "-inform", "DER", "-noout", "-subject", "-issuer", "-dates", "-ext", "subjectAltName"],
            input=der,
            capture_output=True,
            timeout=3,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return {}
    if completed.returncode != 0:
        return {}
    text = completed.stdout.decode("utf-8", errors="replace")
    meta: dict[str, Any] = {}
    subject_line = ""
    issuer_line = ""
    sans: list[str] = []
    in_san = False
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if line.startswith("subject="):
            in_san = False
            subject_line = line[len("subject="):].strip()
            if cn := _extract_cn(subject_line):
                meta["subject_cn"] = cn
        elif line.startswith("issuer="):
            in_san = False
            issuer_line = line[len("issuer="):].strip()
            if cn := _extract_cn(issuer_line):
                meta["issuer_cn"] = cn
        elif line.startswith("notBefore="):
            in_san = False
            meta["not_before"] = _clean_cert_text(line[len("notBefore="):], 64)
        elif line.startswith("notAfter="):
            in_san = False
            meta["not_after"] = _clean_cert_text(line[len("notAfter="):], 64)
        elif line.startswith("X509v3 Subject Alternative Name:"):
            in_san = True
        elif in_san and line:
            for item in line.split(","):
                entry = _clean_cert_text(item.replace("IP Address:", "IP:"), 96)
                if entry and len(sans) < 6:
                    sans.append(entry)
            in_san = False
    if subject_line and issuer_line:
        meta["self_issued"] = subject_line == issuer_line
    if sans:
        meta["sans"] = sans
    return meta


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
    formatted_host = f"[{host}]" if ":" in host else host
    ca_url = f"http://{formatted_host}:{WEB_PANEL_CA_HTTP_PORT}/basaltwater-ca.crt"
    connection = http.client.HTTPConnection(host, WEB_PANEL_CA_HTTP_PORT, timeout=10)
    try:
        connection.request("GET", "/basaltwater-ca.crt")
        with connection.getresponse() as response:
            if response.status != 200:
                raise PanelTrustError(
                    f"Panel CA download from {ca_url} returned HTTP {response.status}",
                    guidance=(
                        f"Confirm the panel serves /basaltwater-ca.crt on port {WEB_PANEL_CA_HTTP_PORT}, "
                        "or supply the CA PEM with --notification-ca-file PATH."
                    ),
                )
            return response.read(_MAX_BYTES + 1)
    except PanelTrustError:
        raise
    except (OSError, http.client.HTTPException) as exc:
        raise PanelTrustError(
            f"Panel CA download from {ca_url} failed ({_safe_os_error(exc)})",
            guidance=(
                f"Allow TCP port {WEB_PANEL_CA_HTTP_PORT} from this sender, "
                "supply the CA PEM with --notification-ca-file PATH, "
                "or use --notification-allow-unverified-https."
            ),
        ) from exc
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


def has_saved_lan_pin(url: str) -> bool:
    """Return whether a saved LAN panel CA pin currently exists for this origin."""
    try:
        validate_lan_panel(url)
        parsed = urlsplit(url)
        host = parsed.hostname
        if host is None:
            return False
        path, _owner = _lan_pin_path(host, parsed.port or 443)
        return path.is_file()
    except (OSError, ValueError):
        return False


def _observed_self_signed_paths() -> list[tuple[Path, int]]:
    uid = os.geteuid()
    shared = (_SHARED_TRUST_DIRECTORY / "observed-self-signed.json", 0)
    if uid == 0:
        return [shared]
    personal = (Path.home() / ".local" / "state" / "basaltwater" / "notification-trust" / "observed-self-signed.json", uid)
    return [personal, shared]


def _origin_hash(host: str, port: int) -> str:
    normalized = host.strip().strip("[]").lower().rstrip(".")
    try:
        canonical = str(ipaddress.ip_address(normalized))
    except ValueError:
        canonical = normalized
    return hashlib.sha256(f"{canonical}/{port}".encode("utf-8")).hexdigest()


def _read_observed_map(path: Path, owner: int) -> dict[str, dict[str, str]]:
    _check_lan_pin_parents(path, owner)
    with directory_fd(str(path.parent)) as directory:
        parent = os.fstat(directory)
        info = os.stat(path.name, dir_fd=directory, follow_symlinks=False)
        if (parent.st_uid != owner or parent.st_mode & 0o022
                or not stat.S_ISREG(info.st_mode) or info.st_uid != owner or info.st_mode & 0o022):
            raise PanelTrustError("Unsafe observed self-signed certificate store")
        data = read_json_file(path.name, dir_fd=directory, max_bytes=_MAX_OBSERVED_BYTES)
    if not isinstance(data, dict):
        raise PanelTrustError("Invalid self-signed certificate store")
    cleaned: dict[str, dict[str, str]] = {}
    for origin_key, entry in data.items():
        if (isinstance(origin_key, str) and re.fullmatch("[0-9a-f]{64}", origin_key)
                and isinstance(entry, dict)
                and isinstance(entry.get("sha256"), str)
                and re.fullmatch("[0-9a-f]{64}", entry["sha256"])
                and isinstance(entry.get("last_seen"), str)):
            cleaned[origin_key] = {
                "sha256": entry["sha256"],
                "first_seen": str(entry.get("first_seen") or entry["last_seen"]),
                "last_seen": entry["last_seen"],
            }
            if "spki_sha256" in entry:
                key_digest = entry["spki_sha256"]
                if not isinstance(key_digest, str) or not re.fullmatch("[0-9a-f]{64}", key_digest):
                    raise PanelTrustError("Invalid self-signed public key fingerprint")
                cleaned[origin_key]["spki_sha256"] = key_digest
    if len(cleaned) != len(data):
        raise PanelTrustError("Invalid self-signed certificate entry")
    return cleaned


def read_observed_self_signed_fingerprint(host: str, port: int, *, strict: bool = False) -> str | None:
    """Read a previously observed self-signed leaf SHA-256 offline."""
    origin_key = _origin_hash(host, port)
    for path, owner in _observed_self_signed_paths():
        try:
            records = _read_observed_map(path, owner)
        except FileNotFoundError:
            continue
        except (OSError, ValueError, PanelTrustError) as exc:
            if strict:
                raise PanelTrustError("Cannot check the existing self-signed receiver identity") from exc
            continue
        entry = records.get(origin_key)
        if entry is not None:
            return entry["sha256"]
    return None


def _public_key_fingerprint(der: bytes) -> str | None:
    """Extract SubjectPublicKeyInfo with OpenSSL. Fall back to exact leaf matching."""
    try:
        result = subprocess.run(
            ["openssl", "x509", "-inform", "DER", "-noout", "-pubkey"],
            input=der, capture_output=True, timeout=3, check=True,
        )
        lines = result.stdout.splitlines()
        if len(lines) < 3 or lines[0] != b"-----BEGIN PUBLIC KEY-----" or lines[-1] != b"-----END PUBLIC KEY-----":
            return None
        spki = base64.b64decode(b"".join(lines[1:-1]), validate=True)
        return hashlib.sha256(spki).hexdigest() if spki else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _check_self_signed_identity(
    host: str, port: int, fingerprint: str, key_digest: str | None, *, remember: bool,
) -> None:
    """Learn a key on first use or from an exact legacy leaf match."""
    origin_key = _origin_hash(host, port)
    paths = _observed_self_signed_paths()
    own_path, own_owner = paths[0]
    try:
        with resource_lock("notification-trust", str(own_path), wait=True):
            records: dict[str, dict[str, str]] = {}
            shared_match = False
            for path, owner in paths:
                try:
                    observed = _read_observed_map(path, owner)
                except FileNotFoundError:
                    continue
                if path == own_path:
                    records = observed
                existing = observed.get(origin_key)
                if existing is None:
                    continue
                same_key = key_digest is not None and existing.get("spki_sha256") == key_digest
                if (existing["sha256"] == fingerprint and key_digest is not None
                        and "spki_sha256" in existing and not same_key):
                    raise PanelTrustError("Inconsistent self-signed certificate and public key fingerprints")
                if existing["sha256"] != fingerprint and not same_key:
                    raise SelfSignedTrustError(
                        "self-signed certificate fingerprint changed "
                        f"(was sha256:{existing['sha256'][:16]}, now sha256:{fingerprint[:16]})",
                        guidance="Verify the replacement independently and supply its certificate or issuing CA with --notification-ca-file PATH.",
                    )
                if path != own_path:
                    shared_match = True
            previous = records.get(origin_key)
            if not remember or (shared_match and previous is None):
                return
            if previous and previous["sha256"] == fingerprint:
                if key_digest is None or "spki_sha256" in previous:
                    return
            if own_owner != os.geteuid() or (previous is None and len(records) >= _MAX_OBSERVED_ORIGINS):
                raise PanelTrustError("Cannot add a self-signed certificate")
            now = datetime.now(timezone.utc).isoformat(timespec="seconds")
            records[origin_key] = {
                "sha256": fingerprint, "first_seen": previous["first_seen"] if previous else now, "last_seen": now,
            }
            if key_digest is not None:
                records[origin_key]["spki_sha256"] = key_digest
            mode = 0o755 if own_owner == 0 else 0o700
            with directory_fd(str(own_path.parent), create=True, mode=mode, exact_create_mode=own_owner == 0) as directory:
                parent = os.fstat(directory)
                if parent.st_uid != own_owner or parent.st_mode & 0o022:
                    raise PanelTrustError("Unsafe self-signed trust directory")
                write_json_atomic(
                    str(own_path), records, mode=0o644 if own_owner == 0 else 0o600,
                    max_bytes=_MAX_OBSERVED_BYTES,
                )
    except (OSError, ValueError, PanelTrustError, ResourceBusyError, ResourceLockSafetyError) as exc:
        raise SelfSignedTrustError(
            "could not verify or save the self-signed receiver identity",
            guidance="Check the sender's notification trust store and capacity, or supply a verified --notification-ca-file PATH.",
        ) from exc


def _probe_peer_certificates(host: str, port: int, *, timeout: float) -> tuple[bytes, list[bytes]]:
    """Fetch peer DER certificates with a zero-credential TLS handshake."""
    probe_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    probe_ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    probe_ctx.check_hostname = False
    probe_ctx.verify_mode = ssl.CERT_NONE
    with socket.create_connection((host, port), timeout=timeout) as raw_sock:
        with probe_ctx.wrap_socket(raw_sock, server_hostname=host) as tls_sock:
            leaf_der = tls_sock.getpeercert(binary_form=True)
            if not leaf_der:
                return b"", []
            if hasattr(tls_sock, "get_unverified_chain"):
                chain = list(tls_sock.get_unverified_chain() or ())
                if chain:
                    return leaf_der, chain
            else:
                # CPython 3.11 and 3.12 expose the chain on the TLS engine,
                # whose certificate objects serialize to PEM by default.
                get_chain = getattr(getattr(tls_sock, "_sslobj", None), "get_unverified_chain", None)
                if get_chain is not None:
                    chain = get_chain()
                    if chain:
                        return leaf_der, [ssl.PEM_cert_to_DER_cert(cert.public_bytes()) for cert in chain]
            return leaf_der, [leaf_der]


def _verify_anchored_peer(
    host: str, port: int, context: ssl.SSLContext, *, timeout: float,
) -> tuple[dict[str, Any], bytes]:
    """Verify the HTTPS listener against the candidate self-signed anchor."""
    with socket.create_connection((host, port), timeout=timeout) as raw_sock:
        with context.wrap_socket(raw_sock, server_hostname=host) as tls_sock:
            peer_cert = tls_sock.getpeercert() or {}
            peer_der = tls_sock.getpeercert(binary_form=True) or b""
            return peer_cert, peer_der


def verify_self_signed_context(
    url: str, *, timeout: float = 10.0, remember: bool = True,
) -> SelfSignedTrustResult:
    """Verify a self-signed certificate with minimal sanity checks and warnings."""
    parsed = urlsplit(url)
    host = parsed.hostname
    if not host:
        raise SelfSignedTrustError(
            "HTTPS target has no hostname",
            guidance="Provide a valid HTTPS webhook URL.",
        )
    port = parsed.port or 443
    try:
        leaf_der, chain_ders = _probe_peer_certificates(host, port, timeout=timeout)
    except ssl.SSLError as exc:
        raise SelfSignedTrustError(
            f"HTTPS TLS handshake failed while inspecting receiver certificate ({type(exc).__name__})",
            guidance="Verify that the receiver supports TLS 1.2 or newer on this port.",
        ) from exc
    except OSError as exc:
        raise SelfSignedTrustError(
            f"could not connect to inspect receiver certificate ({_safe_os_error(exc)})",
            guidance="Verify the receiver is reachable on this host and port.",
        ) from exc
    if not leaf_der:
        raise SelfSignedTrustError(
            "receiver presented no TLS certificate",
            guidance="Check the receiver's HTTPS configuration.",
        )

    anchor_der = chain_ders[-1] if chain_ders else leaf_der
    try:
        anchor_pem = ssl.DER_cert_to_PEM_cert(anchor_der)
        context = ssl.create_default_context(cadata=anchor_pem)
    except (ValueError, ssl.SSLError) as exc:
        raise SelfSignedTrustError(
            "receiver presented an unreadable TLS certificate",
            guidance="Regenerate the receiver's TLS certificate and check its HTTPS configuration.",
        ) from exc
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.check_hostname = True
    context.hostname_checks_common_name = False
    if len(chain_ders) <= 1:
        context.verify_flags |= _X509_V_FLAG_CHECK_SS_SIGNATURE
    context.verify_mode = ssl.CERT_REQUIRED

    try:
        peer_cert, verified_der = _verify_anchored_peer(host, port, context, timeout=timeout)
    except ssl.SSLCertVerificationError as exc:
        code = getattr(exc, "verify_code", None)
        meta = _inspect_der_metadata(leaf_der)
        if code == 10:
            expiry = f" on {meta['not_after']}" if meta.get("not_after") else ""
            raise SelfSignedTrustError(
                f"self-signed certificate rejected (certificate expired{expiry})",
                guidance="Renew the receiver's certificate, or pass --notification-allow-unverified-https to bypass certificate checks.",
                verify_code=code,
            ) from exc
        if code == 9:
            start = f" until {meta['not_before']}" if meta.get("not_before") else ""
            raise SelfSignedTrustError(
                f"self-signed certificate rejected (certificate is not valid{start})",
                guidance="Check system clocks and certificate validity dates, or pass --notification-allow-unverified-https to bypass checks.",
                verify_code=code,
            ) from exc
        if code in (62, 64):
            if meta.get("sans"):
                san_detail = f"certificate covers {', '.join(meta['sans'])}, not '{host}'"
            elif meta.get("subject_cn"):
                san_detail = f"certificate has no Subject Alternative Name (SAN) for '{host}' (only CN={meta['subject_cn']})"
            else:
                san_detail = f"certificate does not cover '{host}'"
            raise SelfSignedTrustError(
                f"self-signed certificate rejected ({describe_cert_verification_error(exc)}: {san_detail})",
                guidance=f"Issue a certificate with SAN covering {host}, connect using a matching hostname, or pass --notification-allow-unverified-https to bypass checks.",
                verify_code=code,
            ) from exc
        if code == 26:
            raise SelfSignedTrustError(
                "self-signed certificate rejected (unsuitable certificate purpose; serverAuth is required)",
                guidance="Reissue the receiver certificate with serverAuth EKU, or pass --notification-allow-unverified-https to bypass checks.",
                verify_code=code,
            ) from exc
        if code == 7:
            raise SelfSignedTrustError(
                "self-signed certificate rejected (invalid cryptographic signature)",
                guidance="Investigate possible tampering and regenerate the receiver's TLS certificate.",
                verify_code=code,
            ) from exc
        if code in (20, 21):
            issuer = f" ('{meta['issuer_cn']}')" if meta.get("issuer_cn") else ""
            raise SelfSignedTrustError(
                f"receiver certificate is signed by an untrusted CA{issuer}, not self-signed",
                guidance="Install the CA in the sender's trust store, supply its PEM with --notification-ca-file PATH, or use --notification-allow-unverified-https.",
                verify_code=code,
            ) from exc
        raise SelfSignedTrustError(
            f"self-signed certificate rejected ({describe_cert_verification_error(exc)})",
            guidance="Inspect the receiver certificate with 'basaltw notify test --probe-only', supply a trusted CA with --notification-ca-file PATH, or pass --notification-allow-unverified-https.",
            verify_code=code,
        ) from exc
    except ssl.SSLError as exc:
        raise SelfSignedTrustError(
            f"HTTPS TLS handshake failed during self-signed verification ({type(exc).__name__})",
            guidance="Check the receiver's TLS configuration or inspect with 'basaltw notify test --probe-only'.",
        ) from exc
    except OSError as exc:
        raise SelfSignedTrustError(
            f"connection failed during self-signed verification ({_safe_os_error(exc)})",
            guidance="Verify receiver connectivity and retry.",
        ) from exc

    if verified_der != leaf_der:
        raise SelfSignedTrustError(
            "receiver presented different certificates across consecutive TLS handshakes",
            guidance="Investigate possible network interception or inconsistent TLS backends before trusting this receiver.",
        )
    if len(chain_ders) <= 1 and peer_cert:
        if peer_cert.get("subject") != peer_cert.get("issuer"):
            raise SelfSignedTrustError(
                "receiver certificate is not self-signed",
                guidance="Supply the issuing CA PEM with --notification-ca-file PATH or use --notification-allow-unverified-https.",
            )

    leaf_fp = hashlib.sha256(leaf_der).hexdigest()
    raw_not_after = peer_cert.get("notAfter") if isinstance(peer_cert.get("notAfter"), str) else None
    not_after = _clean_cert_text(raw_not_after, 64) if raw_not_after else None
    warnings: list[SelfSignedWarning] = []

    # A presented private chain is not authorization to trust its CA for
    # future leaves. Only a directly self-signed receiver can renew by key.
    key_digest = _public_key_fingerprint(leaf_der) if len(chain_ders) <= 1 else None
    _check_self_signed_identity(host, port, leaf_fp, key_digest, remember=remember)

    class VerifiedLeafSocket(ssl.SSLSocket):
        def do_handshake(self, block: bool = False) -> None:
            super().do_handshake(block)
            # The POST and every retry open a fresh connection. Require the
            # leaf we just checked even when the candidate anchor is a CA.
            if self.getpeercert(binary_form=True) != leaf_der:
                raise ssl.SSLCertVerificationError("Webhook certificate changed before delivery")

    context.sslsocket_class = VerifiedLeafSocket
    if not _is_private_or_local_host(host):
        warnings.append(
            SelfSignedWarning(
                summary=f"accepted self-signed certificate (sha256:{leaf_fp[:16]}) on a non-private address",
                guidance="Verify the receiver certificate independently and consider --notification-strict-https or --notification-ca-file PATH.",
            )
        )
    if not_after is not None:
        try:
            remaining = ssl.cert_time_to_seconds(not_after) - time.time()
        except ValueError:
            remaining = None
        if remaining is not None and 0 <= remaining <= _EXPIRING_SOON_SECONDS:
            days = max(0, int(remaining // 86400))
            warnings.append(
                SelfSignedWarning(
                    summary=f"self-signed certificate expires soon ({not_after}, in {days}d)",
                    guidance="Renew the receiver's TLS certificate before it expires.",
                )
            )
    if len(chain_ders) > 1:
        root_fp = hashlib.sha256(anchor_der).hexdigest()
        warnings.append(
            SelfSignedWarning(
                summary=f"accepted unpinned private CA chain (root sha256:{root_fp[:16]})",
                guidance="Verify the private CA independently and supply its PEM with --notification-ca-file PATH.",
            )
        )

    return SelfSignedTrustResult(
        context=context,
        fingerprint=leaf_fp,
        not_after=not_after,
        warnings=tuple(warnings),
    )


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
            raise PanelTrustError(
                f"Unsafe parent directory permissions for LAN panel trust ({parent})",
                guidance="Ensure trust parent directories are owned by root (or this user) and not group/world writable.",
            )


def _read_lan_pin(path: Path, owner: int) -> ssl.SSLContext:
    with directory_fd(str(path.parent)) as directory:
        parent = os.fstat(directory)
        info = os.stat(path.name, dir_fd=directory, follow_symlinks=False)
        if (parent.st_uid != owner or parent.st_mode & 0o022
                or not stat.S_ISREG(info.st_mode) or info.st_uid != owner or info.st_mode & 0o022):
            raise PanelTrustError(
                "Unsafe LAN panel trust record permissions or ownership",
                guidance="Check ownership and mode of /etc/basaltwater/notification-trust (or ~/.local/state/basaltwater/notification-trust).",
            )
        record = read_json_file(path.name, dir_fd=directory, max_bytes=2 * _MAX_BYTES)
    if not isinstance(record, dict):
        raise PanelTrustError(
            "Saved LAN panel trust record is malformed",
            guidance="Inspect 'basaltw notify trust list' and renew trust with 'basaltw notify trust renew INDEX --sha256 HASH'.",
        )
    pem = record.get("certificate")
    if not isinstance(pem, str) or hashlib.sha256(pem.encode("ascii")).hexdigest() != record.get("sha256"):
        raise PanelTrustError(
            "Saved LAN panel trust record does not match its recorded SHA-256",
            guidance="Investigate unexpected local file modification, then renew trust with 'basaltw notify trust renew INDEX --sha256 HASH'.",
        )
    return _context(pem)


def lan_panel_context(url: str, *, enroll: bool, automatic: bool = False) -> ssl.SSLContext | None:
    """Prefer existing pins. Auto-detected links can also use system or self-signed trust."""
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
            if automatic and (not enroll or read_observed_self_signed_fingerprint(host, port, strict=True)):
                # An observed leaf must not be replaced by a fresh CA download.
                return None
            if not enroll or owner != os.geteuid():
                raise PanelTrustError(
                    "LAN panel CA is not enrolled on this sender yet",
                    guidance="Rerun setup or run 'basaltw notify test' to enroll the panel CA on port 8442, or supply it with --notification-ca-file PATH.",
                ) from None
        with resource_lock("notification-trust", str(path)):
            try:
                return _read_lan_pin(path, owner)
            except FileNotFoundError:
                pass
            system_verify_code: int | None = None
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
                    system_verify_code = getattr(exc, "verify_code", None)
                    if system_verify_code not in _UNTRUSTED_ISSUER_VERIFY_CODES:
                        raise
                except (ssl.SSLError, OSError):
                    # Let the normal webhook transport handle TLS handshake errors,
                    # transient retries, queueing, and connection diagnostics instead
                    # of reporting port-443 errors as panel CA download failures.
                    return None
                finally:
                    peer.close()
            try:
                data = _download(host)
            except PanelTrustError:
                if automatic and system_verify_code in SELF_SIGNED_VERIFY_CODES:
                    # Fall back to default self-signed verification with sanity checks.
                    return None
                raise
            if len(data) > _MAX_BYTES:
                raise PanelTrustError(
                    "Downloaded LAN panel CA file exceeds the 64 KiB limit",
                    guidance="Check what is serving /basaltwater-ca.crt on port 8442.",
                )
            pem = data.decode("ascii")
            context = _context(pem)
            # Verify the selected address with the downloaded CA before
            # recording it. No application request or token is sent here.
            peer = http.client.HTTPSConnection(host, port, context=context, timeout=10)
            try:
                peer.connect()
            except ssl.SSLCertVerificationError as exc:
                raise PanelTrustError(
                    f"Downloaded panel CA does not verify the HTTPS listener ({describe_cert_verification_error(exc)})",
                    guidance="Confirm the panel's HTTPS certificate matches its local CA and IP address, or run 'basaltw notify test --probe-only'.",
                ) from exc
            except ssl.SSLError as exc:
                raise PanelTrustError(
                    f"HTTPS TLS handshake with panel listener on port {port} failed after downloading CA ({type(exc).__name__})",
                    guidance="Verify the panel HTTPS port and TLS 1.2+ configuration, or run 'basaltw notify test --probe-only'.",
                ) from exc
            except OSError as exc:
                raise PanelTrustError(
                    f"Could not connect to panel HTTPS listener on port {port} after downloading CA ({_safe_os_error(exc)})",
                    guidance="Verify the web panel HTTPS service is listening on that port and reachable from this sender.",
                ) from exc
            finally:
                peer.close()
            mode = 0o755 if owner == 0 else 0o700
            with directory_fd(str(path.parent), create=True, mode=mode, exact_create_mode=owner == 0) as directory:
                parent = os.fstat(directory)
                if parent.st_uid != owner or parent.st_mode & 0o022:
                    raise PanelTrustError(
                        "Unsafe LAN panel trust directory permissions",
                        guidance="Ensure /etc/basaltwater/notification-trust (or user trust directory) is owned by the sender account and not group/world writable.",
                    )
                write_json_atomic(
                    str(path), {"certificate": pem, "sha256": hashlib.sha256(data).hexdigest()},
                    mode=0o644 if owner == 0 else 0o600,
                )
            return context
    except PanelTrustError:
        raise
    except ssl.SSLCertVerificationError as exc:
        raise PanelTrustError(
            f"LAN panel HTTPS certificate verification failed ({describe_cert_verification_error(exc)})",
            guidance="Inspect the panel certificate with 'basaltw notify test --probe-only' or renew/fix the certificate on the panel host.",
        ) from exc
    except (OSError, ValueError, http.client.HTTPException, ResourceBusyError, ResourceLockSafetyError) as exc:
        raise PanelTrustError(
            f"Could not load or enroll the LAN panel CA ({_safe_os_error(exc)})",
            guidance="Check port 8442 reachability, receiver TLS, and trust directory permissions, or run 'basaltw notify test --probe-only'.",
        ) from exc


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
                raise PanelTrustError(
                    "Cached panel CA file is malformed",
                    guidance="Inspect the cached CA entry or rerun setup after verifying the panel CA hash.",
                )
            data = pem.encode("ascii")
        if len(data) > _MAX_BYTES or hashlib.sha256(data).hexdigest() != digest:
            raise PanelTrustError(
                "Panel CA file SHA-256 does not match the configured .ca-sha256 pin",
                guidance=(
                    "Confirm the panel's CA hash on the panel host with "
                    "'sha256sum /srv/basaltwater/web/basaltwater-ca.crt', then update the pin with "
                    "'basaltw notify trust renew INDEX --sha256 HASH' or "
                    "'basaltw patch HOST USER --notification-panel-ca-sha256 PANEL_HOST HASH'."
                ),
            )
        text = data.decode("ascii")
        context = _context(text)
        if downloaded:
            write_json_atomic(str(path), text, mode=0o644 if os.geteuid() == 0 else 0o600)
        return context
    except PanelTrustError:
        raise
    except (OSError, ValueError, http.client.HTTPException) as exc:
        raise PanelTrustError(
            f"Could not load or save the verified panel CA ({_safe_os_error(exc)})",
            guidance="Check port 8442 connectivity and cache directory permissions, or inspect with 'basaltw notify trust list'.",
        ) from exc

"""Offline inspection and independently verified renewal of panel CA pins."""

from __future__ import annotations

import hashlib
import http.client
import os
import ssl
from urllib.parse import urlsplit

from lib.notification_trust import (
    CA_SUFFIX,
    LAN_FIRST_USE,
    PanelTrustError,
    _MAX_BYTES,
    _cache_path,
    _context,
    _download,
    _lan_pin_path,
    _read_lan_pin,
    read_observed_self_signed_fingerprint,
    split_panel_fragment,
    validate_panel_pin,
)
from lib.atomic_io import read_json_file, read_regular_file, write_json_atomic
from lib.notifications import NotificationConfig, _webhook_request_target, is_panel_link


def _certificate_info(pem: str) -> list[str]:
    """Return SHA-256 certificate fingerprints and expiries from PEM, offline."""
    context = _context(pem)
    certificates = context.get_ca_certs()
    fingerprints = context.get_ca_certs(binary_form=True)
    if not certificates or len(certificates) != len(fingerprints):
        raise PanelTrustError("Certificate metadata is unavailable")
    details = []
    for certificate, der in zip(certificates, fingerprints, strict=True):
        expires = certificate.get("notAfter")
        if not isinstance(expires, str):
            raise PanelTrustError("Certificate has no expiry")
        fingerprint = hashlib.sha256(der).hexdigest()
        details.append(f"fingerprint {fingerprint}; expiry {expires}")
    return details


def _describe_pem(pem: str, source: str) -> str:
    return f"{source}; " + "; ".join(_certificate_info(pem)) + "."


def describe_trust(config: NotificationConfig) -> str:
    """Describe this target's cached trust state without contacting the panel."""
    if config.type == "mailbox" or not config.target.lower().startswith("https://"):
        return "No HTTPS certificate trust applies to this target."
    if config.ca_file and not config.has_panel_pin:
        try:
            pem = read_regular_file(config.ca_file, max_bytes=2 * 1024 * 1024).decode("ascii")
            return _describe_pem(pem, "Trust source configured CA file")
        except (OSError, UnicodeError, ValueError, ssl.SSLError, PanelTrustError):
            return "Trust source configured CA file; certificate metadata unavailable (offline)."
    if not config.has_panel_pin and not config.auto_enroll:
        if config.strict_https is False:
            return "HTTPS certificate verification disabled by configuration."
        policy = (
            "system certificate store (trusts valid self-signed certificates with checks)"
            if config.implicit_tls
            else "strict system certificate store"
        )
        if config.implicit_tls:
            request_url, _, _ = _webhook_request_target(config.target)
            parsed = urlsplit(request_url)
            if parsed.hostname:
                observed = read_observed_self_signed_fingerprint(parsed.hostname, parsed.port or 443)
                if observed:
                    return f"Trust source {policy}; observed self-signed fingerprint {observed}."
        return f"Trust source {policy}."
    request_url, _, digest = _webhook_request_target(config.target)
    parsed = urlsplit(request_url)
    host = parsed.hostname or "panel"
    if digest and digest != LAN_FIRST_USE:
        try:
            pem = read_json_file(str(_cache_path(digest)), max_bytes=2 * _MAX_BYTES)
            if not isinstance(pem, str) or hashlib.sha256(pem.encode("ascii")).hexdigest() != digest:
                return f"Panel {host}: configured CA pin {digest}; cached certificate is missing or does not match."
            return f"Panel {host}: configured CA pin {digest}; " + _describe_pem(pem, "trust source verified CA pin (offline cache)")
        except FileNotFoundError:
            return f"Panel {host}: configured CA pin {digest}; certificate is not cached (offline)."
        except (OSError, UnicodeError, ValueError, ssl.SSLError, PanelTrustError):
            return f"Panel {host}: configured CA pin {digest}; cached certificate is unreadable (offline)."
    if digest == LAN_FIRST_USE or config.auto_enroll:
        try:
            path, owner = _lan_pin_path(parsed.hostname or "", parsed.port or 443)
            _read_lan_pin(path, owner)
            record = read_json_file(str(path), max_bytes=2 * _MAX_BYTES)
            pem = record.get("certificate") if isinstance(record, dict) else None
            if not isinstance(pem, str):
                raise PanelTrustError("Invalid LAN trust record")
            return f"Panel {host}: " + _describe_pem(pem, "trust source saved LAN pin (offline)")
        except FileNotFoundError:
            if config.auto_enroll and digest != LAN_FIRST_USE and parsed.hostname:
                observed = read_observed_self_signed_fingerprint(parsed.hostname, parsed.port or 443)
                if observed:
                    return (
                        f"Panel {host}: LAN pin is not enrolled; "
                        f"observed self-signed fingerprint {observed} (offline)."
                    )
            return f"Panel {host}: LAN pin is not enrolled (offline)."
        except (OSError, UnicodeError, ValueError, ssl.SSLError, PanelTrustError):
            return f"Panel {host}: LAN trust record is unreadable (offline)."
    raise ValueError("Invalid panel trust selection")


def renew_trust(config: NotificationConfig, digest: str) -> str:
    """Verify a supplied CA hash and HTTPS listener, then return the rotated link."""
    if not is_panel_link(config.target):
        raise ValueError("Certificate renewal requires a Basaltwater panel link")
    request_url, _, _old_digest = _webhook_request_target(config.target)
    parsed = urlsplit(request_url)
    host = parsed.hostname
    if host is None:
        raise ValueError("Panel link has no host")
    validate_panel_pin(host, digest)
    data = _download(host)
    if len(data) > _MAX_BYTES or hashlib.sha256(data).hexdigest() != digest:
        raise PanelTrustError("Panel CA file does not match the supplied SHA-256")
    pem = data.decode("ascii")
    context = _context(pem)
    # A TLS handshake verifies the selected listener using only the supplied CA.
    # It sends no bearer token, request path, query, or notification event.
    peer = http.client.HTTPSConnection(host, parsed.port or 443, context=context, timeout=10)
    try:
        peer.connect()
    finally:
        peer.close()
    # Install the verified public CA in the same hash-addressed cache used by sends.
    write_json_atomic(str(_cache_path(digest)), pem, mode=0o644 if os.geteuid() == 0 else 0o600)
    token, _ = split_panel_fragment(urlsplit(config.target).fragment)
    return urlsplit(config.target)._replace(fragment=token + CA_SUFFIX + digest).geturl()

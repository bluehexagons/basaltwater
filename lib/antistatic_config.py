"""Antistatic server addresses and deployment settings."""

from __future__ import annotations

from lib.validation import validate_no_control_characters
from lib.validators import validate_host


DEFAULT_INTERNAL_PORT = 8080
DEFAULT_DB_INTERNAL_PORT = 8081


def parse_antistatic_spec(spec: str, *, strict: bool = False) -> tuple[str, int]:
    """Parse a 'DOMAIN[:port]' spec into (domain, port).

    The port defaults to DEFAULT_INTERNAL_PORT when omitted. Strict mode rejects
    malformed and out-of-range ports instead of applying the legacy fallback.
    """
    spec = spec.strip()
    if spec.isdigit():
        port = int(spec)
        if strict and not 1 <= port <= 65535:
            raise ValueError(f"Antistatic server port must be between 1 and 65535: {port}")
        return "", port
    if ":" in spec:
        domain, _, raw_port = spec.rpartition(":")
        try:
            port = int(raw_port)
        except ValueError:
            if strict:
                raise ValueError(f"Invalid Antistatic server port: {raw_port}") from None
            return domain.strip(), DEFAULT_INTERNAL_PORT
        if strict and not 1 <= port <= 65535:
            raise ValueError(f"Antistatic server port must be between 1 and 65535: {port}")
        return domain.strip(), port
    return spec.strip(), DEFAULT_INTERNAL_PORT


def parse_antistatic_db_spec(spec: str) -> tuple[str, int]:
    """Parse an antistatic-db 'DOMAIN[:port]' spec into (domain, port)."""
    spec = spec.strip()
    if spec.isdigit():
        return "", int(spec)
    if ":" in spec:
        domain, _, raw_port = spec.rpartition(":")
        try:
            return domain.strip(), int(raw_port)
        except ValueError:
            return domain.strip(), DEFAULT_DB_INTERNAL_PORT
    return spec.strip(), DEFAULT_DB_INTERNAL_PORT


def normalize_admin_specs(specs: list[list[str]]) -> list[list[str]]:
    if not isinstance(specs, list):
        raise ValueError("Antistatic deployment admin settings must be a list")
    by_domain: dict[str, str] = {}
    for spec in specs:
        if (not isinstance(spec, list) or len(spec) != 2
                or not all(isinstance(item, str) for item in spec)):
            raise ValueError("Antistatic deployment admin requires DOMAIN USERNAME")
        domain, username = spec
        if not validate_host(domain) or "." not in domain or domain.endswith("."):
            raise ValueError("Antistatic deployment admin requires a deployment hostname")
        domain = domain.lower()
        if username != username.strip() or username.startswith("-") or any(c in username for c in ":,"):
            raise ValueError(f"Invalid Antistatic admin username for {domain}")
        validate_no_control_characters(username, "Antistatic admin username")
        if domain in by_domain and by_domain[domain] != username:
            raise ValueError(f"Conflicting Antistatic admin settings for {domain}")
        by_domain[domain] = username
    return [[domain, username] for domain, username in by_domain.items()]

"""Obtain, renew and publish certificates for the machines of one Headscale network.

Only this server holds the DNS token. A machine is registered once with a request
for its own MagicDNS name; renewals reuse that request, so they need neither the
machine nor the controller. Everything kept here is public information.
"""

from __future__ import annotations

from collections.abc import Collection
from pathlib import Path
import subprocess
import tempfile

from lib.atomic_io import write_bytes_atomic
from lib.concurrency import resource_lock
from lib.headscale.machine_certificate import accept_chain, read_certificate, request_is_for, request_key
from lib.headscale.public_dns import CREDENTIALS_NAME, PublicDNSError, find_zone, parse_credentials
from lib.headscale.server import CERTIFICATES, ServerPaths, regular_bytes
from lib.remote_utils import run
from lib.validators import validate_host

# Nginx serves the .pem files here, so workers must be able to read it.
DIRECTORY = Path(CERTIFICATES)
CREDENTIALS = ServerPaths().private / CREDENTIALS_NAME


class IssueError(RuntimeError):
    """A safe message for the person who runs setup."""


def machine_name(node: dict, base_domain: str) -> str:
    """The MagicDNS name of an enrolled machine; personal devices get no certificate."""
    name = f"{node.get('given_name')}.{base_domain}"
    if not node["tags"] or not node.get("given_name") or not validate_host(name):
        raise IssueError("Only enrolled machines with a service tag and a MagicDNS name get a certificate")
    return name


def registered(directory: Path = DIRECTORY) -> list[str]:
    return sorted(path.stem for path in directory.glob("*.csr"))


def saved_requests(directory: Path = DIRECTORY) -> dict[str, bytes]:
    return {name: regular_bytes(directory / f"{name}.csr") for name in registered(directory)}


def register(name: str, request: str, directory: Path = DIRECTORY) -> None:
    if not request_is_for(request, name):
        raise IssueError("The machine asked for a certificate that is not only its own")
    write_bytes_atomic(str(directory / f"{name}.csr"), request.encode("ascii"), mode=0o644)


def remove(name: str, directory: Path = DIRECTORY) -> None:
    for suffix in ("csr", "pem"):
        (directory / f"{name}.{suffix}").unlink(missing_ok=True)


def _needs_issue(name: str, directory: Path, now: float) -> bool:
    certificate = read_certificate(directory / f"{name}.pem")
    return (certificate is None or certificate.due(now) or certificate.names != {name}
            or certificate.public_key != request_key(directory / f"{name}.csr"))


def _obtain(name: str, directory: Path, credentials: Path) -> None:
    try:
        find_zone(parse_credentials(regular_bytes(credentials).decode("ascii")), name)
    except PublicDNSError as exc:
        raise IssueError(str(exc)) from None
    except (OSError, UnicodeError, ValueError):
        raise IssueError("The control server has no stored DNS token") from None
    request = directory / f"{name}.csr"
    with tempfile.TemporaryDirectory(prefix="headscale-certificate-") as temporary:
        chain = Path(temporary) / "fullchain.pem"
        try:
            result = run([
                "certbot", "certonly", "--non-interactive", "--agree-tos", "--register-unsafely-without-email",
                "--dns-cloudflare", "--dns-cloudflare-credentials", str(credentials),
                "--dns-cloudflare-propagation-seconds", "20", "--csr", str(request),
                "--cert-path", str(Path(temporary) / "cert.pem"), "--chain-path", str(Path(temporary) / "chain.pem"),
                "--fullchain-path", str(chain),
            ], check=False, capture_output=True, timeout=240)
        except (OSError, subprocess.SubprocessError):
            result = None
        if result is None or result.returncode or not chain.is_file():
            raise IssueError("Let's Encrypt issued no certificate. Read /var/log/letsencrypt/letsencrypt.log on the control server")
        try:
            accept_chain(chain, name, request_key(request))
        except ValueError as exc:
            raise IssueError(str(exc)) from None
        write_bytes_atomic(str(directory / f"{name}.pem"), regular_bytes(chain), mode=0o644)


def issue(name: str, request: str, *, now: float, directory: Path = DIRECTORY, credentials: Path = CREDENTIALS) -> str:
    """Register one machine and return its certificate chain."""
    with resource_lock("headscale-certificates", str(directory), wait=True):
        register(name, request, directory)
        if _needs_issue(name, directory, now):
            _obtain(name, directory, credentials)
        return regular_bytes(directory / f"{name}.pem").decode("ascii")


def renew(names: Collection[str] | None, *, now: float, directory: Path = DIRECTORY,
          credentials: Path = CREDENTIALS) -> dict[str, str]:
    """Renew what is due and return each outcome.

    ``names`` holds the enrolled machines, or None when they are unknown. A
    machine that left the network loses its registration here.
    """
    outcomes = {}
    with resource_lock("headscale-certificates", str(directory), wait=True):
        for name in registered(directory):
            if names is not None and name not in names:
                remove(name, directory)
                outcomes[name] = "removed"
            elif _needs_issue(name, directory, now):
                try:
                    _obtain(name, directory, credentials)
                    outcomes[name] = "renewed"
                except IssueError as exc:
                    outcomes[name] = f"failed: {exc}"
    return outcomes

"""Find what would cut off remote access, from the Headscale server itself.

Only the server can see its own certificates, relay and address updates between
setups. Nothing here can notice that the server is off or that a router stopped
forwarding; `headscale-manage check` and a device outside cover those.
"""

from __future__ import annotations

from dataclasses import dataclass
import http.client
from pathlib import Path
import socket
import ssl
import subprocess

from lib.atomic_io import read_json_file
from lib.headscale.certificate_issuer import DIRECTORY, registered
from lib.headscale.machine_certificate import read_certificate
from lib.headscale.reachability import stun_answers
from lib.headscale.server import PUBLISHED_PATH, ServerPaths, health

REPORT = "watch.json"
LOOPBACK = "127.0.0.1"
DNS_STATE = Path("/var/lib/basaltwater-headscale-dns/state.json")
# The updater runs every five minutes and touches its state after each success.
DNS_STALE_SECONDS = 20 * 60
TIMEOUT = 10


@dataclass(frozen=True)
class Problem:
    key: str
    severity: str  # "error" once access is affected, "warning" while there is time.
    message: str


def _site_problem(name: str, path: str, now: float, *, exact: bool = False) -> Problem | None:
    """Request one public site through local Nginx, as a device would see it."""
    try:
        with socket.create_connection((LOOPBACK, 443), timeout=TIMEOUT) as raw, \
                ssl.create_default_context().wrap_socket(raw, server_hostname=name) as stream:
            certificate = stream.getpeercert() or {}
            connection = http.client.HTTPSConnection(name, timeout=TIMEOUT)
            connection.sock = stream
            connection.request("GET", path)
            status = connection.getresponse().status
    except ssl.SSLCertVerificationError as exc:
        return Problem(f"certificate:{name}", "error", f"Devices reject the certificate for {name}: {exc.verify_message}")
    except (OSError, http.client.HTTPException):
        return Problem(f"site:{name}", "error", f"{name} does not answer over HTTPS")
    # A page limited to chosen networks can refuse this server and still work.
    if status >= 500 or exact and status != 200:
        return Problem(f"site:{name}", "error", f"{name} answers with HTTP {status}")
    starts, ends = (ssl.cert_time_to_seconds(str(certificate[key])) for key in ("notBefore", "notAfter"))
    # Certbot renews with a third of the lifetime left, whatever that lifetime is.
    if ends - now < (ends - starts) / 5:
        days = max(0, int((ends - now) // 86400))
        return Problem(f"certificate:{name}", "warning",
                       f"The certificate for {name} expires in {days} day{'' if days == 1 else 's'} and has not renewed. "
                       "Run: certbot renew")
    return None


def _dns_problem(state: Path, now: float) -> Problem | None:
    try:
        age = now - state.stat().st_mtime
    except FileNotFoundError:
        return None  # The first update follows within minutes of setup.
    if age < DNS_STALE_SECONDS:
        return None
    return Problem("public-dns", "warning",
                   f"The public address has not been confirmed for {int(age // 60)} minutes. "
                   "Read: journalctl -u basaltwater-headscale-dns")


def _machine_problems(directory: Path, control: str, now: float) -> list[Problem]:
    """Report enrolled machines whose certificate stopped renewing or is not published."""
    problems = []
    for name in registered(directory):
        certificate = read_certificate(directory / f"{name}.pem")
        if certificate is None or certificate.left(now) < 1 / 5:
            problems.append(Problem(f"machine-certificate:{name}", "warning",
                                    f"The certificate for {name} has not renewed. "
                                    "Read: journalctl -u basaltwater-headscale-certificates"))
        elif not problems and _site_problem(control, f"{PUBLISHED_PATH}{name}.pem", now, exact=True):
            return [Problem("machine-certificates", "warning", "Machines cannot collect renewed certificates, because the "
                            f"Nginx site for {control} was edited. Publish {PUBLISHED_PATH} there again")]
    return problems


def inspect(names: list[str], *, managed_dns: bool, now: float, paths: ServerPaths = ServerPaths(),
            dns_state: Path = DNS_STATE, certificates: Path = DIRECTORY) -> list[Problem]:
    """Check the control name first, then any other public name."""
    problems = []
    try:
        health(paths)
    except (OSError, RuntimeError, subprocess.SubprocessError):
        problems.append(Problem("headscale", "error", "Headscale is not running. Read: journalctl -u headscale"))
    else:
        # Without Headscale these two only repeat the same failure.
        problems.append(_site_problem(names[0], "/health", now, exact=True))
        if not stun_answers(LOOPBACK):
            problems.append(Problem("relay", "error", "The relay does not answer on UDP 3478"))
    problems += [_site_problem(name, "/", now) for name in names[1:]]
    if managed_dns:
        problems.append(_dns_problem(dns_state, now))
    # A site that fails above explains missing publication too.
    if not any(problem and problem.key.endswith(f":{names[0]}") for problem in problems):
        problems += _machine_problems(certificates, names[0], now)
    return [problem for problem in problems if problem]


def read_report(paths: ServerPaths = ServerPaths()) -> dict:
    """Return the last report, or an empty one."""
    try:
        report = read_json_file(str(paths.private / REPORT), max_bytes=65536)
    except (OSError, ValueError):
        return {}
    return report if isinstance(report, dict) else {}

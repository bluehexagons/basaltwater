"""Install, reconcile or remove managed public DNS for a Headscale server."""

from __future__ import annotations

import os
from pathlib import Path
import shlex

from lib.atomic_io import write_bytes_atomic
from lib.config import SetupConfig
from lib.headscale.public_dns import CREDENTIALS_NAME, parse_credentials, public_ipv4, public_names, reconcile_records, render_credentials, validate_token
from lib.headscale.server import ServerPaths, private_directory, regular_bytes
from lib.maintenance_defaults import APT_LOCK_OPTIONS, APT_UPDATE_OPTIONS
from lib.remote_utils import is_dry_run, missing_packages, run
from lib.unit_transaction import remove_units, replace_units, snapshot_unit_file
from web.ssl_steps import LETSENCRYPT_LIVE, obtain_letsencrypt_certificate

PAYLOAD_NAME = "headscale_dns_payload"
PAYLOAD_FILE = f"/opt/basaltwater/{PAYLOAD_NAME}/token"
CREDENTIALS = ServerPaths().private / CREDENTIALS_NAME
CERTBOT_PLUGIN = "python3-certbot-dns-cloudflare"
SERVICE = "basaltwater-headscale-dns.service"
TIMER = "basaltwater-headscale-dns.timer"
SCRIPT = "/opt/basaltwater/common/service_tools/headscale_public_dns.py"


def certificate_credentials(config: SetupConfig) -> str | None:
    """Return the DNS credentials that can prove these names to Let's Encrypt."""
    return str(CREDENTIALS) if config.headscale_dns else None


def _render_units(names: list[str]) -> dict[str, str]:
    # The dynamic user can read the token credential but nothing else private.
    return {
        SERVICE: f"""[Unit]
Description=Keep public Headscale addresses current
Wants=network-online.target
After=network-online.target

[Service]
Type=oneshot
DynamicUser=yes
LoadCredential=cloudflare:{CREDENTIALS}
StateDirectory=basaltwater-headscale-dns
StateDirectoryMode=0700
ExecStart=/usr/bin/python3 -I {SCRIPT} {shlex.join(names)}
TimeoutStartSec=180
CapabilityBoundingSet=
LockPersonality=true
MemoryDenyWriteExecute=true
NoNewPrivileges=true
PrivateDevices=true
ProtectClock=true
ProtectControlGroups=true
ProtectHome=true
ProtectHostname=true
ProtectKernelLogs=true
ProtectKernelModules=true
ProtectKernelTunables=true
RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6
RestrictNamespaces=true
RestrictRealtime=true
SystemCallArchitectures=native
""",
        TIMER: """[Unit]
Description=Check the public Headscale address

[Timer]
OnBootSec=1min
OnActiveSec=5min
OnUnitActiveSec=5min
AccuracySec=30s

[Install]
WantedBy=timers.target
""",
    }


def _token() -> str:
    """Prefer a newly supplied token; otherwise keep the one already stored."""
    if os.path.lexists(PAYLOAD_FILE):
        return validate_token(Path(PAYLOAD_FILE).read_text(encoding="utf-8").strip())
    if CREDENTIALS.exists():
        return parse_credentials(regular_bytes(CREDENTIALS).decode("ascii"))
    raise ValueError("This server has no Cloudflare token for managed DNS. On the controller, save one with "
                     "basaltw credentials cloudflare DOMAIN, then repeat this setup")


def preflight_public_dns(config: SetupConfig) -> None:
    """Fail before package changes when no usable token was supplied or stored."""
    if config.headscale and config.headscale_dns and not (config.dry_run or is_dry_run()):
        _token()


def _renews_with_token(name: str) -> bool | None:
    """Whether Certbot renews this name with the stored token; None if unknown."""
    lineage = os.path.basename(os.path.realpath(LETSENCRYPT_LIVE / name))
    try:
        return str(CREDENTIALS) in (LETSENCRYPT_LIVE.parent / "renewal" / f"{lineage}.conf").read_text(encoding="utf-8")
    except FileNotFoundError:
        return None


def align_certificate_renewal(config: SetupConfig) -> None:
    """Reissue certificates that would renew with the wrong validation method.

    A disabled token is removed only afterwards, so a failed switch keeps the
    working renewal.
    """
    if config.headscale_dns is None or config.dry_run or is_dry_run():
        return
    credentials = certificate_credentials(config)
    changed = False
    for name in public_names(config) if config.headscale else ():
        if _renews_with_token(name) not in {None, bool(credentials)}:
            if not obtain_letsencrypt_certificate([name], config.ssl_email, dns_credentials=credentials, replace=True):
                raise RuntimeError(
                    f"The certificate for {name} still renews the previous way; "
                    + ("check the DNS token" if credentials else "forward TCP 80 or keep --headscale-dns")
                    + ", then rerun setup")
            changed = True
    if changed:
        run(["nginx", "-t"], capture_output=True)
        run(["systemctl", "reload", "nginx"])
    if config.headscale_dns is False:
        CREDENTIALS.unlink(missing_ok=True)
        print("  ✓ Stored DNS token removed; existing public records are unchanged")


def configure_public_dns(config: SetupConfig) -> None:
    """Point the public names here before certificates and devices need them."""
    if config.headscale_dns is None:
        return
    if config.dry_run or is_dry_run():
        print("  [DRY-RUN] Would reconcile public Headscale DNS")
        return
    if not (config.headscale and config.headscale_dns):
        if any(snapshot_unit_file(f"/etc/systemd/system/{unit}") is not None for unit in (TIMER, SERVICE)):
            remove_units((TIMER, SERVICE))
        return
    token = _token()
    names = public_names(config)
    if missing_packages([CERTBOT_PLUGIN]):
        run(["apt-get", *APT_LOCK_OPTIONS, *APT_UPDATE_OPTIONS, "update", "-qq"])
        run(["apt-get", *APT_LOCK_OPTIONS, "install", "-y", "-qq", CERTBOT_PLUGIN],
            env=os.environ | {"DEBIAN_FRONTEND": "noninteractive"})
        if missing_packages([CERTBOT_PLUGIN]):
            raise RuntimeError("Certbot's Cloudflare plugin was not installed")
    changed = reconcile_records(token, names, public_ipv4())
    private_directory(CREDENTIALS.parent)
    # Store the token only after Cloudflare accepted it for these names.
    write_bytes_atomic(str(CREDENTIALS), render_credentials(token).encode(), mode=0o600)
    replace_units(_render_units(names), activate=(TIMER,), preserve_unchanged=True)
    print(f"  ✓ Public DNS {'updated' if changed else 'current'}: {', '.join(names)}")

"""SSL/TLS and Let's Encrypt certificate management."""

from __future__ import annotations
import hashlib
import os
import shlex
import stat
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Optional

from lib.atomic_io import rename_path_durable, write_text_atomic
from lib.maintenance_defaults import APT_LOCK_OPTIONS, APT_UPDATE_OPTIONS
from lib.nginx_config import certificate_is_usable, get_ssl_cert_path
from lib.types import StrList, Deployments

from lib.config import SetupConfig
from lib.remote_utils import is_dry_run, missing_packages, run
from lib.validators import validate_host


CERTBOT_NGINX_DEPLOY_HOOK = (
    "/etc/letsencrypt/renewal-hooks/deploy/50-basaltwater-reload-nginx"
)
MAX_CERTIFICATE_NAMES = 100
LETSENCRYPT_LIVE = Path("/etc/letsencrypt/live")


def _certificate_chain_is_trusted(cert_path: str) -> bool:
    result = run(["openssl", "verify", "-purpose", "sslserver", "-untrusted", cert_path, cert_path],
                 check=False, capture_output=True)
    return result.returncode == 0


def _certificate_is_trusted(cert_path: str, key_path: str, domains: StrList) -> bool:
    return certificate_is_usable(cert_path, key_path, domains) and _certificate_chain_is_trusted(cert_path)


def install_certbot(config: SetupConfig | None = None) -> None:
    packages = ("certbot", "python3-certbot-nginx")
    if is_dry_run():
        print(f"  [DRY-RUN] Would install certificate tools: {', '.join(packages)}")
        return
    missing = missing_packages(packages)
    if not missing:
        print("  ✓ Certbot tools already installed")
        return

    print("  Installing certificate tools...")
    run(["apt-get", *APT_LOCK_OPTIONS, *APT_UPDATE_OPTIONS, "update", "-qq"])
    run(["apt-get", *APT_LOCK_OPTIONS, "install", "-y", "-qq", *missing],
        env=os.environ | {"DEBIAN_FRONTEND": "noninteractive"})
    remaining = missing_packages(packages)
    if remaining:
        raise RuntimeError(f"Certificate tools still missing after installation: {', '.join(remaining)}")
    print("  ✓ Certbot tools installed")


def obtain_letsencrypt_certificate(domains: StrList, email: Optional[str] = None, cert_name: Optional[str] = None,
                                   *, dns_credentials: Optional[str] = None, replace: bool = False) -> bool:
    """
    Obtain a Let's Encrypt certificate for multiple domains using SANs.
    Let's Encrypt allows up to 100 Subject Alternative Names per certificate.

    ``dns_credentials`` proves the names through Cloudflare DNS instead of an
    HTTP request to this host. Certbot renews with the same method, so
    ``replace`` requests a new certificate to change it.
    """
    if not domains:
        return False
    if len(domains) > MAX_CERTIFICATE_NAMES:
        raise ValueError(f"Let's Encrypt supports at most {MAX_CERTIFICATE_NAMES} names per certificate")
    
    if cert_name is None:
        cert_name = domains[0]
    if not validate_host(cert_name) or not all(map(validate_host, domains)):
        raise ValueError("Invalid Let's Encrypt certificate name or hostname")

    alias = LETSENCRYPT_LIVE / cert_name
    if not alias.is_symlink():
        return _obtain_certbot_certificate(domains, email, cert_name, dns_credentials, replace)

    cert_path, key_path = str(alias / "fullchain.pem"), str(alias / "privkey.pem")
    if (not replace and os.path.exists(cert_path) and os.path.exists(key_path)
            and _certificate_is_trusted(cert_path, key_path, domains)):
        print(f"  Certificate '{cert_name}' already exists and is valid, skipping...")
        return True

    # Keep the alias in use while Certbot creates a lineage for this set of names.
    identity = "\n".join([cert_name, *sorted(set(domains))])
    lineage_name = "basaltwater-" + hashlib.sha256(identity.encode("ascii")).hexdigest()
    lineage = LETSENCRYPT_LIVE / lineage_name
    if lineage.is_symlink():
        raise RuntimeError(f"Unexpected symlink for Let's Encrypt lineage {lineage_name}")
    if not _obtain_certbot_certificate(domains, email, lineage_name, dns_credentials, replace):
        return False
    _publish_certificate_alias(alias, lineage)
    return True


def _obtain_certbot_certificate(domains: StrList, email: Optional[str], cert_name: str,
                                dns_credentials: Optional[str] = None, replace: bool = False) -> bool:
    directory = LETSENCRYPT_LIVE / cert_name
    cert_path, key_path = str(directory / "fullchain.pem"), str(directory / "privkey.pem")
    complete_existing_certificate = os.path.exists(cert_path) and os.path.exists(key_path)
    if not replace and complete_existing_certificate and _certificate_is_trusted(cert_path, key_path, domains):
        print(f"  Certificate '{cert_name}' already exists and is valid, skipping...")
        return True
    if not replace and (os.path.exists(cert_path) or os.path.exists(key_path)):
        print(f"  ⚠ Certificate '{cert_name}' is incomplete or invalid; requesting replacement")
    
    print(f"  Obtaining Let's Encrypt certificate for {len(domains)} domain(s): {', '.join(domains)}")
    
    if dns_credentials:
        # Debian's python3-cloudflare always prints upstream's pip upgrade banner.
        print("  Ignore any Cloudflare library upgrade banner below; Debian maintains that package")
        challenge = ["--dns-cloudflare", f"--dns-cloudflare-credentials {shlex.quote(dns_credentials)}",
                     "--dns-cloudflare-propagation-seconds 20"]
    else:
        run("mkdir -p /var/www/letsencrypt/.well-known/acme-challenge")
        challenge = ["--webroot", "-w /var/www/letsencrypt"]

    cmd_parts = [
        "certbot certonly",
        *challenge,
        "--non-interactive",
        "--agree-tos",
    ]
    
    cmd_parts.append(f"--cert-name {shlex.quote(cert_name)}")
    if complete_existing_certificate:
        cmd_parts.append("--force-renewal")
    
    for domain in domains:
        cmd_parts.append(f"-d {shlex.quote(domain)}")
    
    if email:
        cmd_parts.append(f"--email {shlex.quote(email)}")
    else:
        cmd_parts.append("--register-unsafely-without-email")
    
    cmd = " ".join(cmd_parts)
    
    result = run(cmd, check=False)
    
    if result.returncode == 0:
        if _certificate_is_trusted(cert_path, key_path, domains):
            print(f"  ✓ Certificate '{cert_name}' obtained")
            return True
        print(f"  ⚠ Certificate '{cert_name}' failed post-issuance validation")
        return False
    else:
        print(f"  ⚠ Failed to obtain certificate '{cert_name}'")
        return False


def _replace_certificate_alias(alias: Path, lineage: Path) -> None:
    with TemporaryDirectory(prefix=".basaltwater-cert-link-", dir=alias.parent) as temporary:
        replacement = Path(temporary) / "link"
        replacement.symlink_to(os.path.relpath(lineage, alias.parent))
        rename_path_durable(str(replacement), str(alias))
    print(f"  ✓ Linked certificate: {alias.name} -> {lineage.name}")


def _publish_certificate_alias(alias: Path, lineage: Path) -> None:
    if alias.is_symlink() and (previous := Path(os.path.realpath(alias))).is_dir():
        # Older deployments could link a hostname through another alias.
        # Keep those links on their previous certificate before switching the shared alias.
        for sibling in alias.parent.iterdir():
            if sibling.is_symlink() and Path(os.path.abspath(sibling.parent / sibling.readlink())) == alias:
                _replace_certificate_alias(sibling, previous)
    _replace_certificate_alias(alias, lineage)


def create_domain_cert_links(domains: list[str], cert_name: str) -> None:
    """Point deployment aliases at a shared certificate and preserve separate lineages."""
    if not validate_host(cert_name) or not all(map(validate_host, domains)):
        raise ValueError("Invalid Let's Encrypt certificate name or hostname")
    lineage = Path(os.path.realpath(LETSENCRYPT_LIVE / cert_name))
    if not lineage.is_dir():
        raise RuntimeError(f"Certificate directory {lineage} not found")
    for domain in domains:
        alias = LETSENCRYPT_LIVE / domain
        if os.path.realpath(alias) == str(lineage):
            continue
        if not alias.is_symlink() and alias.exists():
            print(f"  ⚠ {alias} exists but is not a symlink, skipping")
            continue
        _publish_certificate_alias(alias, lineage)


def _verify_deployment_certificates(domains: StrList) -> None:
    """Check the certificates Nginx will select, including aliases and trust chains."""
    checked: set[str] = set()
    for domain in domains:
        cert, _ = get_ssl_cert_path(domain)
        if cert != f"/etc/letsencrypt/live/{domain}/fullchain.pem":
            raise RuntimeError(f"No usable Let's Encrypt certificate for {domain}")
        resolved = os.path.realpath(cert)
        if resolved in checked:
            continue
        if not _certificate_chain_is_trusted(cert):
            raise RuntimeError(f"Untrusted Let's Encrypt certificate chain for {domain}")
        checked.add(resolved)


_CERTBOT_NGINX_DEPLOY_HOOK_CONTENT = """#!/bin/sh
set -eu
/usr/sbin/nginx -t
/usr/bin/systemctl reload nginx
"""


def setup_certificate_renewal() -> None:
    print("  Setting up automatic certificate renewal...")

    hook_current = False
    if os.path.isfile(CERTBOT_NGINX_DEPLOY_HOOK) and not os.path.islink(CERTBOT_NGINX_DEPLOY_HOOK):
        try:
            hook_stat = os.stat(CERTBOT_NGINX_DEPLOY_HOOK)
            if stat.S_IMODE(hook_stat.st_mode) == 0o755:
                with open(CERTBOT_NGINX_DEPLOY_HOOK, "r", encoding="utf-8") as hook_file:
                    hook_current = hook_file.read() == _CERTBOT_NGINX_DEPLOY_HOOK_CONTENT
        except OSError:
            hook_current = False
    if not hook_current:
        run("mkdir -p /etc/letsencrypt/renewal-hooks/deploy")
        write_text_atomic(
            CERTBOT_NGINX_DEPLOY_HOOK,
            _CERTBOT_NGINX_DEPLOY_HOOK_CONTENT,
            mode=0o755,
        )

    state_result = run(
        "systemctl show certbot.timer --property=UnitFileState,ActiveState --no-pager",
        check=False,
        capture_output=True,
    )
    timer_state = dict(
        line.split("=", 1)
        for line in (getattr(state_result, "stdout", None) or "").splitlines()
        if "=" in line
    )
    if (
        state_result.returncode != 0
        or timer_state.get("UnitFileState") != "enabled"
        or timer_state.get("ActiveState") != "active"
    ):
        enable_result = run("systemctl enable --now certbot.timer", check=False)
        if enable_result.returncode != 0:
            raise RuntimeError("Failed to enable automatic certificate renewal")

    print("  ✓ Automatic renewal configured")


def setup_ssl_for_deployments(
    deployments: Deployments,
    email: Optional[str] = None,
    enable_https_redirect: bool = True,
    *,
    managed_domains: set[Optional[str]] | None = None,
) -> None:
    """
    Set up Let's Encrypt SSL using SANs for all deployed domains.
    Requests single certificate covering all domains for efficiency.
    """
    print("\n" + "=" * 60)
    print("Setting up Let's Encrypt SSL certificates...")
    print("=" * 60)
    
    grouped_deployments: dict[Optional[str], Deployments] = {}
    for dep in deployments:
        grouped_deployments.setdefault(dep.get('domain'), []).append(dep)

    domain_list = sorted(domain for domain in grouped_deployments if domain)
    if not domain_list:
        print("  No domains to configure SSL for (only local path deployments)")
        return

    if len(domain_list) > MAX_CERTIFICATE_NAMES:
        raise RuntimeError(f"Deployment HTTPS requires {len(domain_list)} names, exceeding the "
                           f"single-certificate limit of {MAX_CERTIFICATE_NAMES}")
    
    print(f"  Requesting certificate for {len(domain_list)} domain(s) using Subject Alternative Names")
    
    cert_name = domain_list[0]
    
    success = obtain_letsencrypt_certificate(domain_list, email, cert_name)
    
    if not success:
        raise RuntimeError("Failed to obtain a trusted certificate for deployments")
    
    print(f"  Creating symbolic links for domain certificate references...")
    create_domain_cert_links(domain_list, cert_name)
    _verify_deployment_certificates(domain_list)
    
    print("\n  Regenerating nginx configurations to use Let's Encrypt certificates...")
    
    from lib.nginx_config import create_nginx_sites_for_groups
    
    create_nginx_sites_for_groups(
        grouped_deployments, enable_https_redirect=enable_https_redirect,
        **({"managed_domains": managed_domains} if managed_domains is not None else {}),
    )
    
    setup_certificate_renewal()
    
    print("  ✓ SSL setup complete")
    print(f"  ✓ Verified trusted certificate coverage for all {len(domain_list)} domain(s)")

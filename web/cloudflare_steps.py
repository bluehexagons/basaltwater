"""Cloudflare tunnel preconfiguration steps."""

from __future__ import annotations

import os
import shlex
import sys
from collections.abc import Iterable

from lib.atomic_io import write_text_atomic
from lib.config import SetupConfig
from lib.machine_state import can_manage_firewall
from lib.remote_utils import run
from lib.setup_prompts import PROMPT_RELAY_ENV
from lib.validation import validate_cloudflare_tunnel_name
from lib.validators import validate_ip_address
from web.cloudflare_firewall import normalize_access_sources, reconcile_tunnel_firewall, validate_direct_service_port


NGINX_CLOUDFLARE_CONF = "/etc/nginx/conf.d/cloudflare.conf"
NGINX_CLOUDFLARE_CONF_DIR = "/etc/nginx/conf.d"
CLOUDFLARE_SETUP_HELPER = "/usr/local/bin/setup-cloudflare-tunnel"
CLOUDFLARE_SETUP_SOURCE = "/opt/basaltwater/web/service_tools/setup_cloudflare_tunnel.py"


def _allow_antistatic_direct_access_for_cloudflare(config: SetupConfig) -> bool:
    """Preserve antistatic direct-access ports that Cloudflare tunnels cannot proxy."""
    if not config.antistatic_server:
        return False

    from game.antistatic_steps import DEFAULT_STUN_PORT, get_antistatic_public_firewall_rules
    from lib.antistatic_config import parse_antistatic_spec

    domain, port = parse_antistatic_spec(config.antistatic_server)
    if not domain:
        validate_direct_service_port(port)
    rules = get_antistatic_public_firewall_rules(domain, port)
    allowed_ports = ", ".join(f"{rule_port}/{protocol}" for rule_port, protocol, _ in rules)
    for rule_port, protocol, comment in rules:
        run(
            f"ufw allow {rule_port}/{protocol} comment {shlex.quote(comment)}",
        )
    print(f"  ✓ Preserved direct antistatic access: {allowed_ports}")
    print(
        "  ℹ Cloudflare tunnels do not proxy UDP; antistatic still needs "
        f"direct IP reachability on {DEFAULT_STUN_PORT}/udp"
    )
    return True


def configure_cloudflare_firewall(config: SetupConfig) -> None:
    """Configure firewall for Cloudflare tunnel and preserve required direct-access rules."""
    sources = normalize_access_sources(config.effective_access_sources())
    if not can_manage_firewall(config.machine_type):
        print("  ✓ Skipping Cloudflare firewall policy (machine cannot manage UFW)")
        return
    tunnel_status = run(
        "systemctl is-active --quiet cloudflared",
        check=False,
        capture_output=True,
    )
    if tunnel_status.returncode != 0:
        raise RuntimeError(
            "Refusing to close public HTTP/HTTPS ports before cloudflared is active"
        )

    reconcile_tunnel_firewall(
        allow_direct=bool(config.cloudflare_allow_direct), sources=sources,
        command_runner=run,
    )
    antistatic_direct_access = _allow_antistatic_direct_access_for_cloudflare(config)

    if antistatic_direct_access:
        print("  ✓ Firewall configured for Cloudflare tunnel with antistatic direct access")
    else:
        print("  ✓ Firewall configured for Cloudflare tunnel; declared direct-service rules retained")


def create_cloudflared_config_directory(config: SetupConfig) -> None:
    """Create cloudflared configuration directory structure."""
    config_dir = "/etc/cloudflared"
    
    if os.path.exists(config_dir):
        print(f"  ✓ Cloudflared config directory already exists")
        return
    
    os.makedirs(config_dir, mode=0o755, exist_ok=True)
    
    config_template_dir = os.path.join(os.path.dirname(__file__), '..', 'web', 'config')
    template_path = os.path.join(config_template_dir, 'cloudflare_tunnel_readme.md')
    with open(template_path, 'r', encoding='utf-8') as f:
        readme_content = f.read()
    
    with open(os.path.join(config_dir, "README.md"), "w") as f:
        f.write(readme_content)
    
    print(f"  ✓ Created {config_dir} with setup instructions")


def configure_nginx_for_cloudflare(config: SetupConfig) -> None:
    """Configure nginx to trust Cloudflare IPs and use real visitor IPs."""
    del config
    cloudflare_conf = NGINX_CLOUDFLARE_CONF
    previous_config = None
    if os.path.exists(cloudflare_conf):
        with open(cloudflare_conf, 'r', encoding='utf-8') as f:
            previous_config = f.read()

    config_template_dir = os.path.join(os.path.dirname(__file__), '..', 'web', 'config')
    template_path = os.path.join(config_template_dir, 'cloudflare_ips.conf')
    with open(template_path, 'r', encoding='utf-8') as f:
        cloudflare_config = f.read()

    if previous_config == cloudflare_config and not os.path.islink(cloudflare_conf):
        os.chmod(cloudflare_conf, 0o644)
        print("  ✓ Nginx already configured to trust Cloudflare IPs")
        return

    os.makedirs(NGINX_CLOUDFLARE_CONF_DIR, exist_ok=True)
    write_text_atomic(cloudflare_conf, cloudflare_config, mode=0o644)

    validation = run("nginx -t", check=False, capture_output=True)
    if validation.returncode != 0:
        if previous_config is None:
            os.unlink(cloudflare_conf)
        else:
            write_text_atomic(cloudflare_conf, previous_config, mode=0o644)
        detail = getattr(validation, "stderr", "") or getattr(validation, "stdout", "")
        raise RuntimeError(
            f"Nginx rejected the Cloudflare configuration: {detail.strip() or 'nginx -t failed'}"
        )

    reload_result = run("systemctl reload nginx", check=False, capture_output=True)
    if reload_result.returncode != 0:
        if previous_config is None:
            os.unlink(cloudflare_conf)
        else:
            write_text_atomic(cloudflare_conf, previous_config, mode=0o644)
        detail = getattr(reload_result, "stderr", "") or getattr(reload_result, "stdout", "")
        raise RuntimeError(
            f"Nginx could not reload the Cloudflare configuration: "
            f"{detail.strip() or 'reload failed'}"
        )

    print("  ✓ Nginx configured and reloaded to trust Cloudflare IPs")


def install_cloudflared_service_helper(config: SetupConfig) -> None:
    """Create symlink for Cloudflare tunnel setup script."""
    helper_script = CLOUDFLARE_SETUP_HELPER
    source_script = CLOUDFLARE_SETUP_SOURCE
    if not os.path.exists(source_script):
        raise RuntimeError(f"Cloudflare setup script not found: {source_script}")
    if os.path.lexists(helper_script):
        if not os.path.islink(helper_script):
            raise RuntimeError(f"Refusing to replace unmanaged Cloudflare helper: {helper_script}")
        if os.readlink(helper_script) == source_script:
            print("  ✓ Cloudflare tunnel setup script already available")
            return
    
    run(["ln", "-sfn", source_script, helper_script])
    
    print(f"  ✓ Linked setup script: {helper_script}")


def _managed_hostnames(config: SetupConfig, deployed_hostnames: Iterable[str]) -> list[str]:
    """Select public routes declared by this Cloudflare setup."""
    from lib.antistatic_config import parse_antistatic_db_spec, parse_antistatic_spec
    from lib.gogs_config import parse_gogs_spec

    hostnames = set(deployed_hostnames)
    if config.artifact_deployments:
        hostnames = {name for name in hostnames if "." in name and not validate_ip_address(name)}
    if config.enable_webhook_builds and config.webhook_domain:
        hostnames.add(config.webhook_domain)
    if config.gogs:
        hostnames.add(parse_gogs_spec(config.gogs[0], strict=True)[0])
    if config.antistatic_server:
        hostnames.add(parse_antistatic_spec(config.antistatic_server, strict=True)[0])
    if config.antistatic_db:
        hostnames.add(parse_antistatic_db_spec(config.antistatic_db)[0])
    return sorted(hostnames - {""})


def run_cloudflare_tunnel_setup(
    config: SetupConfig, *, allow_create: bool = False, deployed_hostnames: Iterable[str] = (),
) -> bool:
    """Refresh a tunnel, or walk through initial creation when setup permits it."""
    helper_script = CLOUDFLARE_SETUP_SOURCE
    sources = normalize_access_sources(config.effective_access_sources())
    policy_args = ['--allow-direct' if config.cloudflare_allow_direct else '--no-allow-direct']
    if sources:
        for source in sources:
            policy_args.extend(['--access-source', source])
    else:
        policy_args.append('--clear-access-sources')
    if allow_create:
        selected = _managed_hostnames(config, deployed_hostnames)
        if config.artifact_deployments:
            # Keep previously selected, enabled origins alongside this setup's releases.
            policy_args.append("--preserve-managed-hostnames")
        elif not selected:
            policy_args.append("--clear-managed-hostnames")
        for hostname in selected:
            policy_args.extend(["--managed-hostname", hostname])
    
    if not os.path.exists(helper_script):
        raise RuntimeError(f"Cloudflare setup script not found: {helper_script}")
    
    state_file = "/etc/cloudflared/tunnel-state.json"
    if not os.path.exists(state_file):
        if not allow_create:
            return False
        can_prompt = os.environ.get(PROMPT_RELAY_ENV) == "1" or (sys.stdin.isatty() and sys.stdout.isatty())
        if not can_prompt:
            raise RuntimeError("Initial Cloudflare tunnel setup needs an interactive terminal; rerun this setup command from a terminal")
        command = [sys.executable, "-u", helper_script]
        if config.friendly_name:
            try:
                name = validate_cloudflare_tunnel_name(config.friendly_name)
            except ValueError:
                pass
            else:
                command.extend(["--tunnel-name", name])
        command.extend(policy_args)
        print("  Starting the Cloudflare authentication and tunnel setup wizard...")
        result = run(command, check=False, interactive=True, timeout=None)
        if result.returncode != 0:
            raise RuntimeError("Cloudflare tunnel creation or activation did not complete")
        return True
    
    print("  Updating Cloudflare tunnel configuration...")
    
    result = run(
        [sys.executable, '-u', helper_script, '--non-interactive', *policy_args],
        check=False,
        capture_output=True,
    )
    
    if result.returncode == 0:
        print("  ✓ Cloudflare tunnel configuration updated")
        return True

    detail = getattr(result, "stderr", "") or getattr(result, "stdout", "")
    raise RuntimeError(
        "Cloudflare tunnel update or activation failed: "
        f"{detail.strip() or f'exit code {result.returncode}'}"
    )

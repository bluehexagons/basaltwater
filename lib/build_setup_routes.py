"""Read-only inspection of generated Nginx sites before builder conversion."""

from __future__ import annotations

import json
import shlex
import subprocess
from collections.abc import Sequence

from lib.build_delivery import DeliveryPlan
from lib.build_selection import SSHEndpoint
from lib.machine_state import PERSISTENT_SETUP_CONFIG_FILE
from lib.nginx_config import GENERATED_CONFIG_MARKER, NGINX_SITES_AVAILABLE_DIR, NGINX_SITES_ENABLED_DIR
from lib.nginx_validation import validate_nginx_path
from lib.ssh_utils import build_ssh_command, strict_ssh_transport


# Run on the existing target before uploading an updated runtime. Standard
# generated locations serve files or proxy immediately after the opening line.
# Redirects, ACME, dotfile rules and other infrastructure locations are excluded.
_PROBE = r"""
import json, os, re, stat, sys

profile_path, available, enabled, marker = sys.argv[1:]

def read_regular(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or info.st_uid != os.geteuid() or info.st_mode & 0o022):
            raise ValueError('unsafe configuration file')
        data = stream.read(1024 * 1024 + 1)
    if len(data) > 1024 * 1024:
        raise ValueError('oversized configuration file')
    return data.decode('utf-8')

def managed(content):
    return marker in content or all(token in content for token in (
        'map $uri $assets_expires_', 'map $uri $assets_cc_',
        'location /.well-known/acme-challenge/', 'add_header Strict-Transport-Security',
    ))

def inspect():
    profile = read_regular(profile_path)
    artifact = profile is not None and json.loads(profile).get('artifact_deployments') is True
    desired = json.load(sys.stdin)
    for directory in (available, enabled):
        if os.path.islink(directory):
            raise ValueError('unsafe Nginx directory')
    if os.path.lexists(os.path.join(os.path.dirname(available), '.basaltwater-nginx-operation.json')):
        return {'status': 'nginx_pending'}
    for domain, paths in desired.items():
        name = domain.replace('.', '_')
        source = os.path.join(available, name)
        live = os.path.join(enabled, name)
        installed = read_regular(source)
        if os.path.islink(live):
            destination = os.path.normpath(os.path.join(enabled, os.readlink(live)))
            if destination != source or installed is None:
                return {'status': 'unreadable', 'domain': domain}
            active = installed
        else:
            active = read_regular(live)
        if any(text is not None and not managed(text) for text in (installed, active)):
            return {'status': 'unmanaged', 'domain': domain}
        if active is not None and not artifact:
            routes = {path.rstrip('/') or '/' for path in re.findall(
                r'^    location (/[A-Za-z0-9/._-]*) \{\n        (?:root|alias|proxy_pass) ',
                active, re.MULTILINE,
            )}
            if not routes or '    server_name ' + domain + ';' not in active.splitlines():
                return {'status': 'unreadable', 'domain': domain}
            missing = sorted(routes.difference(paths))
            if missing:
                return {'status': 'missing', 'domain': domain, 'path': missing[0]}
    return {'status': 'ok'}

try:
    print(json.dumps(inspect()))
except (AttributeError, OSError, ValueError):
    print(json.dumps({'status': 'unreadable'}))
"""


def preflight_conversion_routes(endpoint: SSHEndpoint, plans: Sequence[DeliveryPlan]) -> None:
    """Refuse when the full cohort would remove a currently managed route."""
    desired: dict[str, set[str]] = {}
    for plan in plans:
        for component in plan.deployment["components"]:
            desired.setdefault(component["domain"], set()).add(component["path"])
    payload = json.dumps({domain: sorted(paths) for domain, paths in desired.items()}, sort_keys=True).encode()
    with strict_ssh_transport(endpoint.host, identity_file=endpoint.identity_file,
                              known_hosts_path=endpoint.known_hosts_file, port=endpoint.port):
        command = build_ssh_command(endpoint.host, "root", remote_command=shlex.join([
            "python3", "-I", "-B", "-c", _PROBE, PERSISTENT_SETUP_CONFIG_FILE,
            NGINX_SITES_AVAILABLE_DIR, NGINX_SITES_ENABLED_DIR, GENERATED_CONFIG_MARKER,
        ]))
    unavailable = "Cannot verify the target's saved profile and enabled Nginx routes over pinned SSH."
    try:
        result = subprocess.run(command, input=payload, capture_output=True, timeout=60, check=True)
        if len(result.stdout) > 8192:
            raise ValueError("oversized route response")
        value = json.loads(result.stdout)
        if not isinstance(value, dict):
            raise ValueError("invalid route response")
    except (OSError, ValueError, subprocess.SubprocessError):
        raise ValueError(unavailable) from None
    if value == {"status": "ok"}:
        return
    if value == {"status": "nginx_pending"}:
        raise ValueError("The target has an unfinished Nginx operation. Reconcile it before converting.")
    status, domain = value.get("status"), value.get("domain")
    if isinstance(domain, str) and domain in desired:
        if status == "missing":
            path = validate_nginx_path(value.get("path"))
            raise ValueError(
                f"Conversion would remove the enabled Nginx route {domain}{path}. "
                "Include its deployment and manifest route, or retire it through source-built setup first."
            )
        if status == "unmanaged":
            raise ValueError(f"Conversion would replace unmanaged Nginx configuration for {domain}.")
        if status == "unreadable":
            raise ValueError(f"Cannot verify the existing Nginx routes for {domain} before conversion.")
    raise ValueError(unavailable)

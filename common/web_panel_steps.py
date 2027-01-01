"""Install the optional authenticated basaltwater web panel."""

from __future__ import annotations

import grp
from collections.abc import Mapping
import hashlib
import json
import os
import pwd
import re
import secrets
import shutil
import stat
import tempfile
import time
from typing import Any

from common.service_tools.web_panel_ca_install import PUBLIC_TRUST_PATH, certificate_download_ip, ssh_target_host
from common.service_tools.web_panel_features import AGENT_TOOLS as PANEL_AGENT_TOOLS
from common.web_panel_events import (
    WEB_PANEL_AUDIT_DIR,
    WEB_PANEL_AUDIT_SNAPSHOT,
    WEB_PANEL_DATA_DIR,
    WEB_PANEL_INGEST_TOKEN,
    WEB_PANEL_NOTIFICATION_DIR,
    WEB_PANEL_NOTIFICATION_ENDPOINT,
    WEB_PANEL_NOTIFICATION_LOG,
    load_ingest_token,
    notification_acknowledgments_path,
)
from lib.atomic_io import read_regular_file, write_json_atomic, write_text_atomic
from lib.auth_failure_bans import (
    configure_nginx_auth_failure_ban,
    remove_nginx_auth_failure_ban,
)
from lib.config import SetupConfig, WEB_PANEL_CA_HTTP_PORT
from lib.data_actions import DATA_CONTROL, DATA_SOCKET, DATA_STATE
from lib.github_runner_config import PROFILE as GITHUB_RUNNER_PROFILE
from lib.machine_state import can_manage_auditd
from lib.maintenance_results import recorder_lines
from lib.nginx_public_name import with_public_name
from lib.privilege_setup import integrated_approvals
from lib.remote_utils import install_package, is_dry_run, is_service_active, run
from lib.unit_transaction import UnitOwnership, remove_units, replace_units, snapshot_unit_file, unit_ownership
from lib.validation import validate_filesystem_path
from lib.validators import validate_username
from lib.headscale.portal import managed_installed
from lib.systemd_values import quote_unit_value


WEB_PANEL_SERVICE_NAME = "basaltwater-web-panel"
WEB_PANEL_SERVICE_FILE = f"/etc/systemd/system/{WEB_PANEL_SERVICE_NAME}.service"
RECOVERY_SOCKET_UNIT = "basaltwater-data-recovery.socket"
RECOVERY_SERVICE_UNIT = "basaltwater-data-recovery.service"
WEB_PANEL_AUDIT_SERVICE_NAME = "basaltwater-web-panel-audit"
WEB_PANEL_AUDIT_SERVICE_FILE = (
    f"/etc/systemd/system/{WEB_PANEL_AUDIT_SERVICE_NAME}.service"
)
WEB_PANEL_AUDIT_TIMER_FILE = (
    f"/etc/systemd/system/{WEB_PANEL_AUDIT_SERVICE_NAME}.timer"
)
WEB_PANEL_CONFIG_DIR = "/etc/basaltwater/web-panel"
WEB_PANEL_MANIFEST = f"{WEB_PANEL_CONFIG_DIR}/config.json"
WEB_PANEL_AUTH_FILE = f"{WEB_PANEL_CONFIG_DIR}/htpasswd"
WEB_PANEL_PAYLOAD_FILE = "/opt/basaltwater/web_panel_payload/htpasswd"
WEB_PANEL_SOCKET = "/run/basaltwater-web-panel/http.sock"
WEB_PANEL_SCRIPT = "/opt/basaltwater/common/service_tools/web_panel_service.py"
WEB_PANEL_AUDIT_SCRIPT = (
    "/opt/basaltwater/common/service_tools/web_panel_audit_export.py"
)
WEB_PANEL_NGINX_SITE = "/etc/nginx/sites-available/basaltwater-web-panel"
WEB_PANEL_NGINX_LINK = "/etc/nginx/sites-enabled/basaltwater-web-panel"
WEB_PANEL_AUTH_FAILURE_LOG = "/var/log/nginx/basaltwater-web-panel-auth-failures.log"
_NGINX_MARKER = "# Managed by basaltwater web panel"
_SERVICE_MARKER = "# Managed by basaltwater web panel"
_INGEST_TOKEN_PATTERN = re.compile(r"^[A-Za-z0-9_-]{32,256}$")
_WEB_PANEL_SYSTEM_USER = "basaltwater-web-panel"


def _url_host(host: str) -> str:
    return f"[{host}]" if ":" in host and not host.startswith("[") else host


def web_panel_url(config: SetupConfig) -> str | None:
    """Return the externally useful web panel URL for summaries."""

    if config.web_panel_port is None:
        return None
    scheme = "https" if config.enable_ssl else "http"
    default_port = 443 if scheme == "https" else 80
    suffix = "" if config.web_panel_port == default_port else f":{config.web_panel_port}"
    return f"{scheme}://{_url_host(config.host)}{suffix}/"


def _split_service_spec(spec: str, default_port: int) -> tuple[str, int]:
    normalized = spec.strip()
    if normalized.isdigit():
        return "", int(normalized)
    if ":" not in normalized:
        return normalized, default_port
    domain, separator, raw_port = normalized.rpartition(":")
    if separator and raw_port.isdigit():
        return domain, int(raw_port)
    return normalized, default_port


def _http_url(host: str, port: int | None, scheme: str) -> str:
    default_port = 443 if scheme == "https" else 80
    suffix = "" if port is None or port == default_port else f":{port}"
    return f"{scheme}://{_url_host(host)}{suffix}/"


def _preferred_host(config: SetupConfig, identities: list[str]) -> str:
    if config.system_hostname:
        return config.system_hostname
    return next(
        (
            identity
            for identity in identities
            if identity not in {"localhost", "127.0.0.1", "::1"}
        ),
        identities[0],
    )


def build_web_panel_manifest(
    config: SetupConfig,
    identities: list[str],
    remote_host: str | None = None,
    public_name: str | None = None,
) -> dict[str, Any]:
    """Build non-secret configured service and access metadata."""

    host = _preferred_host(config, identities)
    services: list[dict[str, Any]] = []
    if config.privilege_broker_port is not None:
        from lib.privilege_setup import privilege_broker_origin

        services.append({"label": "Privilege approvals", "url": privilege_broker_origin(config) + "/",
                         "description": "Review privileged operations using the separate approval password"})
    access: list[dict[str, str]] = [
        {
            "label": "SSH",
            "value": f"ssh {config.username}@{host}",
            "description": "Shell and file transfer",
        }
    ]

    if config.system_type == "server_web" and not (
        config.web_panel_port == 80 and not config.enable_ssl
    ):
        services.append(
            {
                "label": "Web server",
                "url": _http_url(host, None, "http"),
                "description": "Default Nginx site",
            }
        )

    if config.system_type == "server_proxmox":
        services.append(
            {
                "label": "Proxmox VE",
                "url": _http_url(host, 8006, "https"),
                "description": "Native Proxmox host and guest management",
            }
        )

    if config.gogs:
        domain, port = _split_service_spec(str(config.gogs[0]), 3000)
        if domain or config.effective_gogs_sources():
            scheme = "https" if config.enable_ssl or config.enable_cloudflare else "http"
            public_port = None if config.enable_cloudflare and domain else port
            services.append(
                {
                    "label": "Gogs",
                    "url": _http_url(domain or host, public_port, scheme),
                    "description": "Git repositories",
                }
            )

    if config.homebox:
        from lib.homebox_config import homebox_settings

        homebox = homebox_settings(config)
        if homebox["domain"]:
            services.append({
                "label": "HomeBox",
                "url": _http_url(homebox["domain"], homebox["public_port"], "https"),
                "description": "Inventory and attachments",
                "probe": {"kind": "homebox", "port": homebox["port"]},
            })

    if config.guacamole:
        services.append({"label": "Desktop (Guacamole)",
                         "url": _http_url(host, config.web_panel_port, "https") + "desktop/",
                         "description": "View and control the shared XRDP desktop"})
        services.append({"label": "Console (Guacamole)",
                         "url": _http_url(host, config.web_panel_port, "https") + "console/",
                         "description": "Unix shell in the browser without starting the desktop"})

    for label, spec, default_port, description in (
        ("Antistatic lobby", config.antistatic_server, 8080, "Game lobby"),
        ("Antistatic DB", config.antistatic_db, 8081, "Game database"),
    ):
        if not spec:
            continue
        domain, port = _split_service_spec(spec, default_port)
        scheme = (
            "https"
            if domain and (config.enable_ssl or config.enable_cloudflare)
            else "http"
        )
        services.append(
            {
                "label": label,
                "url": _http_url(domain or host, None if domain else port, scheme),
                "description": description,
            }
        )

    if config.enable_rdp:
        access.append(
            {
                "label": "Remote desktop",
                "value": f"{_url_host(host)}:3389",
                "description": "RDP client connection",
            }
        )
    if config.enable_samba:
        access.append(
            {
                "label": "Samba / SMB",
                "value": f"//{_url_host(host)}",
                "description": "Authenticated file shares",
            }
        )
        for share in config.samba_shares or []:
            if len(share) >= 2:
                access.append(
                    {
                        "label": f"SMB share: {share[1]}_{share[0]}",
                        "value": f"smb://{_url_host(host)}/{share[1]}_{share[0]}",
                        "description": str(share[2]) if len(share) >= 3 else "",
                    }
                )

    title = config.friendly_name or config.system_hostname or _preferred_host(
        config, identities
    )
    publishing_tools = set(config.publishing_tools or [])
    if "publishing" in (config.godot_bundles or []):
        publishing_tools.update(("butler", "steamcmd"))
    if config.install_butler:
        publishing_tools.add("butler")
    if config.install_steamcmd:
        publishing_tools.add("steamcmd")
    manifest = {
        "version": 1,
        "title": title,
        "host": host,
        "system_type": config.system_type,
        "username": config.username,
        "services": services,
        "access": access,
        "features": {
            "approvals": integrated_approvals(config),
            "managed_headscale": managed_installed(),
            "agent_tools": [tool for tool in config.selected_agent_tools() if tool in PANEL_AGENT_TOOLS],
            "publishing_tools": sorted(publishing_tools),
            "git": bool(config.has_agent_features() or config.git_credentials
                        or config.git_ca_pems or config.clear_git_credentials),
            "t3code": "t3code" in (config.web_interfaces or []),
            "notification_ingest": config.web_panel_notification_ingest is True,
            "guacamole": config.guacamole is True,
            "audit": can_manage_auditd(config.machine_type, config.system_type),
        },
    }
    # Setup reached the machine at config.host, so prefer it for SSH enrollment.
    if ssh_host := ssh_target_host(config.host, host):
        manifest["ssh_host"] = ssh_host
    if config.web_panel_port is not None:
        scheme = "https" if config.enable_ssl else "http"
        manifest["panel_url"] = _http_url(host, config.web_panel_port, scheme)
        if config.enable_ssl:
            static_addresses = [
                address for value in (config.static_ipv4, config.static_ipv6)
                if value and (address := certificate_download_ip(value.partition("/")[0])) in identities
            ]
            fallback_ip = certificate_download_ip(config.host, *static_addresses, *identities)
            if fallback_ip:
                manifest["ca_fallback_ip"] = fallback_ip
            manifest["identities"] = identities
            if remote_host in identities:
                manifest["remote_host"] = remote_host
                if public_name == remote_host:
                    manifest["public_name"] = public_name
                access.append({"label": "From other networks",
                               "value": _http_url(remote_host, config.web_panel_port, scheme),
                               "description": "Devices with Tailscale in this machine’s network"})
    return manifest


def render_web_panel_nginx(
    identities: list[str],
    port: int,
    *,
    cert_path: str | None = None,
    key_path: str | None = None,
    http2: bool = True,
    notification_ingest: bool = False,
    guacamole: bool = False,
    github_runner_registration: bool = False,
    ca_https_download: bool = False,
    approvals: bool = False,
    public_name: Mapping[str, str] | None = None,
) -> str:
    """Render the Basic-Auth reverse proxy for the Unix-socket app."""

    ssl = cert_path is not None and key_path is not None
    if guacamole and not ssl:
        raise ValueError("Guacamole browser access requires HTTPS")
    listen_options = " ssl" if ssl else ""
    if ssl and port == WEB_PANEL_CA_HTTP_PORT:
        raise ValueError("The HTTPS panel cannot use the public CA HTTP port")
    tls = ""
    if ssl:
        tls = f"""
    ssl_certificate {cert_path};
    ssl_certificate_key {key_path};
    ssl_protocols TLSv1.2 TLSv1.3;
    ssl_session_cache shared:basaltwater_web_panel:10m;
    ssl_session_timeout 1d;
"""
        # An IP request can negotiate HTTP/2 with the default site before
        # Host selects the panel. Nginx returns 421 if the panel disallows it.
        if http2:
            tls += "    http2 on;\n"
    server_names = " ".join(_url_host(identity) for identity in identities)
    ca_download = ""
    ca_tls_location = ""
    public_trust = ""
    if ssl:
        from common.godot_web_steps import GODOT_WEB_CA_DOWNLOAD

        # Certificate enrollment must work before sign-in, so each Basic-Auth
        # 401 carries the public trust page as its body. Only these exact paths
        # skip authentication; the rewrite drops query strings, and the empty
        # identity headers keep the backend from treating them as signed in.
        public_locations = "".join(f"""
    location = {path} {{
        auth_basic off;
        limit_except GET {{ deny all; }}
        limit_req zone=basaltwater_web_panel_auth burst=10 nodelay;
        limit_req_status 429;
        rewrite ^ {path}? break;
        proxy_pass http://unix:{WEB_PANEL_SOCKET};
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header X-Basaltwater-User "";
        proxy_set_header Authorization "";
        proxy_connect_timeout 5s;
        proxy_read_timeout 10s;
        proxy_send_timeout 10s;
    }}
""" for path in (PUBLIC_TRUST_PATH, "/favicon.svg"))
        public_trust = f"""
    error_page 401 {PUBLIC_TRUST_PATH};
{public_locations}"""

        if ca_https_download:
            ca_tls_location = f"""
    location = /basaltwater-ca.crt {{
        auth_basic off;
        limit_except GET {{ deny all; }}
        alias {GODOT_WEB_CA_DOWNLOAD};
        default_type application/x-x509-ca-cert;
        add_header Cache-Control "no-store" always;
        add_header X-Content-Type-Options "nosniff" always;
    }}
"""
        ca_download = f"""
# Public certificate only: no panel, credentials, redirects, or site content.
server {{
    listen {WEB_PANEL_CA_HTTP_PORT};
    listen [::]:{WEB_PANEL_CA_HTTP_PORT};
    server_name _;
    auth_basic off;
    autoindex off;
    access_log off;
    location = /basaltwater-ca.crt {{
        limit_except GET {{ deny all; }}
        alias {GODOT_WEB_CA_DOWNLOAD};
        default_type application/x-x509-ca-cert;
        add_header Content-Disposition 'attachment; filename="basaltwater-ca.crt"';
        add_header Cache-Control "no-store" always;
        add_header X-Content-Type-Options "nosniff" always;
    }}
    location / {{ return 404; }}
}}
"""
    ingest_zone = (
        "limit_req_zone $binary_remote_addr "
        "zone=basaltwater_web_panel_ingest:10m rate=30r/m;\n"
        "map $http_authorization $basaltwater_ingest_authorization {\n"
        '    default "";\n'
        '    "~^Bearer " $http_authorization;\n'
        "}\n"
        if notification_ingest
        else ""
    )
    ingest_location = ""
    if notification_ingest:
        ingest_location = f"""
    location = {WEB_PANEL_NOTIFICATION_ENDPOINT} {{
        auth_basic off;
        limit_except POST {{ deny all; }}
        limit_req zone=basaltwater_web_panel_ingest burst=10 nodelay;
        limit_req_status 429;
        client_max_body_size 64k;
        proxy_pass http://unix:{WEB_PANEL_SOCKET}:{WEB_PANEL_NOTIFICATION_ENDPOINT};
        proxy_http_version 1.1;
        proxy_set_header Authorization $basaltwater_ingest_authorization;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_connect_timeout 5s;
        proxy_read_timeout 10s;
        proxy_send_timeout 10s;
    }}
"""
    desktop_location = ""
    if guacamole:
        from lib.guacamole_config import HTTP_SOCKET

        desktop_location = f"""
    location ~ ^/(desktop|console)/ {{
        limit_req zone=basaltwater_web_panel_auth burst=10 nodelay;
        limit_req_status 429;
        proxy_pass http://unix:{HTTP_SOCKET};
        proxy_http_version 1.1;
        proxy_set_header Host $http_host;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header X-Guacamole-User $remote_user;
        proxy_set_header Authorization "";
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection "upgrade";
        proxy_connect_timeout 5s;
        proxy_read_timeout 90s;
        proxy_send_timeout 90s;
        proxy_buffering off;
        # Preserve fail2ban's authentication-failure evidence without logging
        # request URLs, attachment capabilities, or credentials.
        access_log {WEB_PANEL_AUTH_FAILURE_LOG} basaltwater_web_panel_auth
            if=$basaltwater_web_panel_auth_failure;
    }}
"""
    registration_location = ""
    if github_runner_registration and ssl:
        from lib.github_runner_registration import ENDPOINT, MAX_REQUEST_BYTES

        registration_location = f"""
    location = {ENDPOINT} {{
        limit_except POST {{ deny all; }}
        limit_req zone=basaltwater_web_panel_auth burst=1 nodelay;
        limit_req_status 429;
        client_max_body_size {MAX_REQUEST_BYTES};
        client_body_buffer_size {MAX_REQUEST_BYTES};
        client_body_in_file_only off;
        proxy_request_buffering off;
        proxy_pass http://unix:{WEB_PANEL_SOCKET}:{ENDPOINT};
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header X-Basaltwater-User $remote_user;
        proxy_set_header Authorization "";
        proxy_connect_timeout 5s;
        proxy_read_timeout 250s;
        proxy_send_timeout 10s;
    }}
"""
    approval_location = ""
    if approvals:
        from common.service_tools.privilege_approval_secrets import ACTIONS, MAX_IMPORT_FORM_BYTES, SECTIONS
        from lib.privilege_policy import PANEL_APPROVAL_SOCKET

        approval_location = f"""
    # The panel runs as the account that submits requests and shares this origin
    # with their reviews. The approval service refuses anything but a page the
    # user opened. These rules stop a panel response from working around that:
    # by installing a worker, keeping a handle to a review it opened, moving the
    # origin to another server or redirecting internally.
    if ($http_service_worker) {{ return 403; }}
    proxy_hide_header Cross-Origin-Opener-Policy;
    proxy_hide_header Alt-Svc;
    proxy_ignore_headers X-Accel-Redirect;

    # The coding-user application cannot make decisions on these routes.
    location ~ "^/(approvals(?:/admin(?:/[a-z-]+)?)?$|requests/[a-f0-9]{{32}}(?:/(?:log|log[.]txt|stop))?$)" {{
        limit_req zone=basaltwater_web_panel_auth burst=5 nodelay;
        limit_req_status 429;
        client_max_body_size 2k;
        add_header Cross-Origin-Opener-Policy "same-origin" always;
        proxy_pass http://unix:{PANEL_APPROVAL_SOCKET};
        proxy_http_version 1.1;
        proxy_set_header Host $http_host;
        proxy_set_header X-Basaltwater-User $remote_user;
        proxy_set_header Authorization "";
        proxy_connect_timeout 5s;
        proxy_read_timeout 10s;
        proxy_send_timeout 10s;
    }}

    # Entered and exported secrets pass through memory only, never a temporary file.
    location ~ "^/secrets(?:/(?:{'|'.join(SECTIONS)})|/[a-f0-9]{{32}}(?:/(?:{'|'.join(ACTIONS)}))?)?$" {{
        limit_req zone=basaltwater_web_panel_auth burst=20 nodelay;
        limit_req_status 429;
        client_max_body_size {MAX_IMPORT_FORM_BYTES};
        client_body_buffer_size {MAX_IMPORT_FORM_BYTES};
        client_body_in_file_only off;
        proxy_request_buffering off;
        proxy_buffering off;
        add_header Cross-Origin-Opener-Policy "same-origin" always;
        proxy_pass http://unix:{PANEL_APPROVAL_SOCKET};
        proxy_http_version 1.1;
        proxy_set_header Host $http_host;
        proxy_set_header X-Basaltwater-User $remote_user;
        proxy_set_header Authorization "";
        proxy_connect_timeout 5s;
        proxy_read_timeout 60s;
        proxy_send_timeout 60s;
    }}
"""
    return f"""{_NGINX_MARKER}
limit_req_zone $binary_remote_addr zone=basaltwater_web_panel_auth:10m rate=120r/m;
{ingest_zone}

map "$http_authorization:$status" $basaltwater_web_panel_auth_failure {{
    default 0;
    ~^.+:401$ 1;
}}

log_format basaltwater_web_panel_auth '$remote_addr [$time_local] basaltwater-auth-failure';
{ca_download}
""" + with_public_name(f"""
server {{
    listen {port}{listen_options};
    listen [::]:{port}{listen_options};
    server_name {server_names};
{tls}
    access_log {WEB_PANEL_AUTH_FAILURE_LOG} basaltwater_web_panel_auth
        if=$basaltwater_web_panel_auth_failure;
    auth_basic "basaltwater web panel";
    auth_basic_user_file {WEB_PANEL_AUTH_FILE};
    client_max_body_size 32k;
{public_trust}
{ingest_location}
{desktop_location}
{registration_location}
{approval_location}
{ca_tls_location}

    location = /actions/headscale {{
        limit_except POST {{ deny all; }}
        # Opening the page counts too, and a mistyped code needs another try.
        limit_req zone=basaltwater_web_panel_auth burst=5 nodelay;
        limit_req_status 429;
        client_max_body_size 16k;
        client_body_buffer_size 16k;
        client_body_in_file_only off;
        proxy_request_buffering off;
        proxy_pass http://unix:{WEB_PANEL_SOCKET}:/actions/headscale;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header X-Basaltwater-User $remote_user;
        proxy_set_header Authorization "";
        proxy_connect_timeout 5s;
        proxy_read_timeout 10s;
        proxy_send_timeout 10s;
    }}

    location / {{
        # A save can immediately redirect to a page with scripts and live reads.
        # Queue five more requests at the existing rate after the immediate burst.
        limit_req zone=basaltwater_web_panel_auth burst=10 delay=5;
        limit_req_status 429;
        proxy_pass http://unix:{WEB_PANEL_SOCKET}:/;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Basaltwater-User $remote_user;
        proxy_set_header Authorization "";
        proxy_connect_timeout 5s;
        proxy_read_timeout 35s;
        proxy_send_timeout 35s;
    }}
}}
""", public_name)


def _read_htpasswd_file(
    path: str,
    expected_username: str | None = None,
) -> bytes:
    if os.path.islink(path) or not os.path.isfile(path):
        raise RuntimeError(f"Web panel auth must be a regular file: {path}")
    payload = read_regular_file(path, max_bytes=64 * 1024, label="Web panel auth")
    try:
        records = [line for line in payload.decode("utf-8").replace("\r\n", "\n").split("\n") if line]
    except UnicodeDecodeError as exc:
        raise RuntimeError("Web panel auth file must be UTF-8 text") from exc
    if not records:
        raise RuntimeError("Web panel auth file has no user records")
    usernames: list[str] = []
    for record in records:
        username, separator, password_hash = record.partition(":")
        if (
            not separator
            or not validate_username(username)
            or not password_hash.startswith("$")
            or any(ord(character) < 32 or ord(character) == 127 for character in record)
        ):
            raise RuntimeError("Web panel auth file contains an invalid record")
        usernames.append(username)
    if expected_username is not None and usernames != [expected_username]:
        raise RuntimeError(
            "Web panel auth must contain exactly the setup username; "
            "supply --web-panel-password to replace it"
        )
    return payload


def _replace_auth_file(payload: bytes) -> None:
    descriptor, temporary = tempfile.mkstemp(prefix=".htpasswd-", dir=WEB_PANEL_CONFIG_DIR)
    try:
        with os.fdopen(descriptor, "wb") as file_obj:
            file_obj.write(payload)
        os.chmod(temporary, 0o640)
        os.replace(temporary, WEB_PANEL_AUTH_FILE)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def preflight_web_panel_auth(expected_username: str) -> tuple[bytes | None, bytes | None]:
    """Validate the login that will protect the panel before changing the requester."""
    validate_filesystem_path(WEB_PANEL_CONFIG_DIR, must_exist=False)
    if os.path.lexists(WEB_PANEL_CONFIG_DIR) and (
        os.path.islink(WEB_PANEL_CONFIG_DIR)
        or not os.path.isdir(WEB_PANEL_CONFIG_DIR)
    ):
        raise RuntimeError(f"Refusing unsafe web panel config path: {WEB_PANEL_CONFIG_DIR}")
    staged = existing = None
    if os.path.lexists(WEB_PANEL_PAYLOAD_FILE):
        staged = _read_htpasswd_file(WEB_PANEL_PAYLOAD_FILE, expected_username)
    if os.path.lexists(WEB_PANEL_AUTH_FILE):
        existing = _read_htpasswd_file(WEB_PANEL_AUTH_FILE, None if staged else expected_username)
    elif staged is None:
        raise RuntimeError("The web panel needs --web-panel-password on first setup")
    return existing, staged


def _install_auth_file(expected_username: str) -> tuple[bool, bytes | None]:
    existing, desired = preflight_web_panel_auth(expected_username)
    os.makedirs(WEB_PANEL_CONFIG_DIR, mode=0o750, exist_ok=True)
    changed = desired is not None and existing != desired
    if desired is not None and changed:
        _replace_auth_file(desired)
    web_account = pwd.getpwnam("www-data")
    os.chown(WEB_PANEL_CONFIG_DIR, 0, web_account.pw_gid)
    os.chmod(WEB_PANEL_CONFIG_DIR, 0o750)
    os.chown(WEB_PANEL_AUTH_FILE, 0, web_account.pw_gid)
    os.chmod(WEB_PANEL_AUTH_FILE, 0o640)
    return changed, existing


def _restore_auth_file(previous: bytes | None) -> None:
    """Restore credentials after a later panel configuration failure."""

    if previous is None:
        try:
            os.unlink(WEB_PANEL_AUTH_FILE)
        except FileNotFoundError:
            return
    else:
        _replace_auth_file(previous)
        web_account = pwd.getpwnam("www-data")
        os.chown(WEB_PANEL_AUTH_FILE, 0, web_account.pw_gid)
        os.chmod(WEB_PANEL_AUTH_FILE, 0o640)
    if shutil.which("nginx"):
        run("systemctl reload nginx", check=False)


def _ensure_event_storage(service_user: str) -> None:
    """Create separate least-privilege audit and notification data stores."""

    service_account = pwd.getpwnam(service_user)
    storage_parent = os.path.dirname(os.path.abspath(WEB_PANEL_DATA_DIR))
    validate_filesystem_path(storage_parent, must_exist=False)
    if os.path.lexists(storage_parent) and (
        os.path.islink(storage_parent) or not os.path.isdir(storage_parent)
    ):
        raise RuntimeError(f"Refusing unsafe web panel storage parent: {storage_parent}")
    # The durable setup state directory is root-only by default.  Grant the
    # panel group traversal of the parent while keeping directory listing and
    # all unrelated state files private.
    os.makedirs(storage_parent, mode=0o710, exist_ok=True)
    os.chown(storage_parent, 0, service_account.pw_gid)
    os.chmod(storage_parent, 0o710)
    for path in (WEB_PANEL_DATA_DIR, WEB_PANEL_AUDIT_DIR, WEB_PANEL_NOTIFICATION_DIR):
        validate_filesystem_path(path, must_exist=False)
        if os.path.lexists(path) and (
            os.path.islink(path) or not os.path.isdir(path)
        ):
            raise RuntimeError(f"Refusing unsafe web panel data path: {path}")
        os.makedirs(path, mode=0o750, exist_ok=True)
    os.chown(WEB_PANEL_DATA_DIR, 0, service_account.pw_gid)
    os.chown(WEB_PANEL_AUDIT_DIR, 0, service_account.pw_gid)
    os.chown(
        WEB_PANEL_NOTIFICATION_DIR,
        service_account.pw_uid,
        service_account.pw_gid,
    )
    os.chmod(WEB_PANEL_DATA_DIR, 0o750)
    os.chmod(WEB_PANEL_AUDIT_DIR, 0o2750)
    os.chmod(WEB_PANEL_NOTIFICATION_DIR, 0o700)
    acknowledgments_path = notification_acknowledgments_path(WEB_PANEL_NOTIFICATION_LOG)
    for path in (
        WEB_PANEL_AUDIT_SNAPSHOT,
        WEB_PANEL_NOTIFICATION_LOG,
        acknowledgments_path,
    ):
        if os.path.lexists(path) and (
            os.path.islink(path) or not os.path.isfile(path)
        ):
            raise RuntimeError(f"Refusing unsafe web panel event file: {path}")
    if os.path.exists(WEB_PANEL_AUDIT_SNAPSHOT):
        os.chown(WEB_PANEL_AUDIT_SNAPSHOT, 0, service_account.pw_gid)
        os.chmod(WEB_PANEL_AUDIT_SNAPSHOT, 0o640)
    for path in (WEB_PANEL_NOTIFICATION_LOG, acknowledgments_path):
        if os.path.exists(path):
            os.chown(
                path,
                service_account.pw_uid,
                service_account.pw_gid,
            )
            os.chmod(path, 0o600)


def _validate_web_panel_service_account(account: pwd.struct_passwd) -> None:
    try:
        primary_group = grp.getgrgid(account.pw_gid)
    except KeyError as exc:
        raise RuntimeError(
            f"Refusing incompatible {_WEB_PANEL_SYSTEM_USER} service account"
        ) from exc
    group_is_shared = bool(primary_group.gr_mem) or any(
        other.pw_name != account.pw_name and other.pw_gid == account.pw_gid
        for other in pwd.getpwall()
    )
    if (
        account.pw_name != _WEB_PANEL_SYSTEM_USER
        or account.pw_uid == 0
        or account.pw_gid == 0
        or account.pw_dir != "/nonexistent"
        or account.pw_shell not in {"/usr/sbin/nologin", "/sbin/nologin"}
        or primary_group.gr_name != _WEB_PANEL_SYSTEM_USER
        or group_is_shared
    ):
        raise RuntimeError(
            f"Refusing incompatible {_WEB_PANEL_SYSTEM_USER} service account"
        )


def _ensure_web_panel_service_account(config: SetupConfig) -> pwd.struct_passwd:
    """Return the panel identity, creating a dedicated one for root setups."""

    if config.username != "root":
        return pwd.getpwnam(config.username)
    if not validate_username(_WEB_PANEL_SYSTEM_USER):
        raise RuntimeError("The managed web panel service username is invalid")
    try:
        account = pwd.getpwnam(_WEB_PANEL_SYSTEM_USER)
    except KeyError:
        run(
            [
                "useradd",
                "--system",
                "--user-group",
                "--home-dir",
                "/nonexistent",
                "--no-create-home",
                "--shell",
                "/usr/sbin/nologin",
                _WEB_PANEL_SYSTEM_USER,
            ],
            check=True,
        )
        try:
            account = pwd.getpwnam(_WEB_PANEL_SYSTEM_USER)
        except KeyError as exc:
            raise RuntimeError(
                "The web panel service account was not available after creation"
            ) from exc
    _validate_web_panel_service_account(account)
    return account


def _validate_ingest_token_path() -> None:
    validate_filesystem_path(WEB_PANEL_INGEST_TOKEN, must_exist=False)
    if os.path.lexists(WEB_PANEL_INGEST_TOKEN) and (
        os.path.islink(WEB_PANEL_INGEST_TOKEN)
        or not os.path.isfile(WEB_PANEL_INGEST_TOKEN)
    ):
        raise RuntimeError(
            f"Refusing unsafe notification ingest token: {WEB_PANEL_INGEST_TOKEN}"
        )


def _install_ingest_token(enabled: bool, service_gid: int) -> bool:
    """Create or remove the notification API token without rotating it on setup."""

    _validate_ingest_token_path()
    if not enabled:
        try:
            os.unlink(WEB_PANEL_INGEST_TOKEN)
            return True
        except FileNotFoundError:
            return False

    existing = None
    if os.path.exists(WEB_PANEL_INGEST_TOKEN):
        existing = load_ingest_token(WEB_PANEL_INGEST_TOKEN)
    token = existing or secrets.token_urlsafe(32)
    if not _INGEST_TOKEN_PATTERN.fullmatch(token):
        raise RuntimeError("Generated an invalid notification ingest token")
    changed = existing is None
    if changed:
        write_text_atomic(WEB_PANEL_INGEST_TOKEN, token + "\n", mode=0o640)
    os.chown(WEB_PANEL_INGEST_TOKEN, 0, service_gid)
    os.chmod(WEB_PANEL_INGEST_TOKEN, 0o640)
    return changed


def _ensure_nginx(*, https: bool) -> bool:
    """Start Nginx and report whether to enable per-server HTTP/2."""
    if not install_package("nginx", "nginx", "apt-get install -y -qq nginx"):
        raise RuntimeError("Failed to install Nginx for the web panel")
    if not is_service_active("nginx"):
        run("systemctl enable --now nginx", check=True)
    if not https:
        return False
    # Debian 12's Nginx predates the per-server directive. Leave its shared
    # listen options alone so that the panel still works on those hosts.
    build = run("nginx -V", capture_output=True).stderr
    version = re.search(r"nginx/(\d+)\.(\d+)\.(\d+)", build)
    return (version is not None and tuple(map(int, version.groups())) >= (1, 25, 1)
            and "--with-http_v2_module" in build.split())


def _restore_nginx_site(previous: str | None, link_created: bool) -> None:
    if previous is None:
        try:
            os.unlink(WEB_PANEL_NGINX_SITE)
        except FileNotFoundError:
            pass
    else:
        write_text_atomic(WEB_PANEL_NGINX_SITE, previous, mode=0o644)
    if link_created:
        try:
            os.unlink(WEB_PANEL_NGINX_LINK)
        except FileNotFoundError:
            pass


def _write_nginx_site(content: str) -> bool:
    previous = None
    if os.path.lexists(WEB_PANEL_NGINX_SITE):
        if os.path.islink(WEB_PANEL_NGINX_SITE) or not os.path.isfile(WEB_PANEL_NGINX_SITE):
            raise RuntimeError(f"Refusing unmanaged web panel Nginx site: {WEB_PANEL_NGINX_SITE}")
        with open(WEB_PANEL_NGINX_SITE, encoding="utf-8") as file_obj:
            previous = file_obj.read()
        if _NGINX_MARKER not in previous:
            raise RuntimeError(f"Refusing unmanaged web panel Nginx site: {WEB_PANEL_NGINX_SITE}")
    link_exists = os.path.lexists(WEB_PANEL_NGINX_LINK)
    if link_exists:
        if not (
            os.path.islink(WEB_PANEL_NGINX_LINK)
            and os.path.realpath(WEB_PANEL_NGINX_LINK) == WEB_PANEL_NGINX_SITE
            and previous is not None
        ):
            raise RuntimeError(f"Refusing unmanaged web panel Nginx link: {WEB_PANEL_NGINX_LINK}")
    site_changed = previous != content
    changed = site_changed or not link_exists
    link_created = False
    reload_attempted = False
    try:
        if site_changed:
            write_text_atomic(WEB_PANEL_NGINX_SITE, content, mode=0o644)
        if not link_exists:
            os.symlink(WEB_PANEL_NGINX_SITE, WEB_PANEL_NGINX_LINK)
            link_created = True
        validation = run("nginx -t", check=False, capture_output=True)
        if validation.returncode != 0:
            raise RuntimeError("Nginx rejected the web panel configuration")
        if changed:
            reload_attempted = True
            run("systemctl reload nginx", check=True)
    except Exception:
        if site_changed or link_created:
            _restore_nginx_site(previous, link_created)
        if reload_attempted:
            try:
                rollback_validation = run(
                    "nginx -t", check=False, capture_output=True
                )
                if rollback_validation.returncode == 0:
                    run("systemctl reload nginx", check=False)
            except Exception:
                pass
        raise
    return changed


def _is_managed_service(content: str) -> bool:
    return _SERVICE_MARKER in content or (
        "Description=basaltwater web panel" in content
        and f"ExecStart=/usr/bin/python3 {WEB_PANEL_SCRIPT} " in content
    )


def _verify_service_socket() -> None:
    """Keep application readiness inside the unit recovery boundary."""
    for _attempt in range(25):
        if os.path.exists(WEB_PANEL_SOCKET) and is_service_active(WEB_PANEL_SERVICE_NAME):
            return
        time.sleep(0.2)
    status = run(
        f"systemctl status {WEB_PANEL_SERVICE_NAME}.service --no-pager --lines=20",
        check=False, capture_output=True,
    )
    detail = (getattr(status, "stderr", "") or getattr(status, "stdout", "")).strip()
    message = "The web panel service did not create its HTTP socket"
    raise RuntimeError(message + (f":\n{detail}" if detail else ""))


def _recovery_units(unit_dir: str) -> tuple[str, ...]:
    units = (RECOVERY_SOCKET_UNIT, RECOVERY_SERVICE_UNIT)
    for unit in units:
        path = os.path.join(unit_dir, unit)
        saved = snapshot_unit_file(path)
        if saved is not None and not saved["content"].startswith(_SERVICE_MARKER + "\n"):
            raise RuntimeError(f"Refusing unmanaged web panel recovery unit: {path}")
    return units


def _configure_recovery_service(account: pwd.struct_passwd) -> None:
    unit_dir = os.path.dirname(WEB_PANEL_SERVICE_FILE)
    socket_unit, service_unit = _recovery_units(unit_dir)
    replace_units({
        socket_unit: f"""{_SERVICE_MARKER}
[Unit]
Description=basaltwater scrub recovery socket

[Socket]
ListenStream={DATA_SOCKET}
SocketMode=0660
SocketGroup={account.pw_gid}
RemoveOnStop=true

[Install]
WantedBy=sockets.target
""",
        service_unit: f"""{_SERVICE_MARKER}
[Unit]
Description=basaltwater scrub recovery dispatcher
PartOf={socket_unit}

[Service]
User=root
ExecStart=/usr/bin/python3 -I {DATA_CONTROL} --uid {account.pw_uid}
StateDirectory={os.path.basename(os.path.dirname(DATA_STATE))}
StateDirectoryMode=0700
UMask=0077
NoNewPrivileges=true
PrivateDevices=true
PrivateTmp=true
ProtectSystem=strict
ProtectHome=true
ProtectKernelTunables=true
ProtectKernelModules=true
ProtectControlGroups=true
RestrictAddressFamilies=AF_UNIX
LimitCORE=0
""",
    }, activate=(socket_unit,), deactivate=(socket_unit,), unit_dir=unit_dir)


def _configure_service(config: SetupConfig, home: str) -> bool:
    service_user = (
        config.username if config.username != "root" else _WEB_PANEL_SYSTEM_USER
    )
    service_home = home if service_user == config.username else "/nonexistent"
    mount_dependency = ""
    if config.username != "root" and config.storage_mounts:
        mount_dependency = f"RequiresMountsFor={quote_unit_value(service_home)}\n"
    service_account = pwd.getpwnam(service_user)
    web_account = pwd.getpwnam("www-data")
    isolation = ""
    if config.system_type == "server_proxmox":
        from common.proxmox_web_panel_steps import PROXMOX_PANEL_INACCESSIBLE_PATHS

        isolation = PROXMOX_PANEL_INACCESSIBLE_PATHS + "\n"
    content = f"""{_SERVICE_MARKER}
[Unit]
Description=basaltwater web panel
After=network-online.target nginx.service
Wants=network-online.target
{mount_dependency}
[Service]
Type=simple
User={service_user}
Group={service_account.pw_gid}
SupplementaryGroups=www-data{"" if config.harden_user else " systemd-journal"}
RuntimeDirectory=basaltwater-web-panel
RuntimeDirectoryMode=0711
UMask=0007
Environment={quote_unit_value('HOME=' + service_home)}
Environment=XDG_RUNTIME_DIR=/run/user/{service_account.pw_uid}
Environment=DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/{service_account.pw_uid}/bus
ExecStart=/usr/bin/python3 {WEB_PANEL_SCRIPT} --config {WEB_PANEL_MANIFEST} --socket {WEB_PANEL_SOCKET} --socket-group {web_account.pw_gid}
Restart=on-failure
RestartSec=5
NoNewPrivileges=true
PrivateDevices=true
PrivateTmp=true
ProtectSystem=full
{isolation}ProtectControlGroups=true
ProtectKernelModules=true
ProtectKernelTunables=true
LockPersonality=true
RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6
RestrictSUIDSGID=true
LimitCORE=0
StandardOutput=null
StandardError=journal

[Install]
WantedBy=multi-user.target
"""
    previous = None
    if os.path.lexists(WEB_PANEL_SERVICE_FILE) and (
        os.path.islink(WEB_PANEL_SERVICE_FILE)
        or not os.path.isfile(WEB_PANEL_SERVICE_FILE)
    ):
        raise RuntimeError(
            f"Refusing unmanaged web panel service: {WEB_PANEL_SERVICE_FILE}"
        )
    try:
        with open(WEB_PANEL_SERVICE_FILE, encoding="utf-8") as file_obj:
            previous = file_obj.read()
    except FileNotFoundError:
        pass
    if previous is not None and not _is_managed_service(previous):
        raise RuntimeError(
            f"Refusing unmanaged web panel service: {WEB_PANEL_SERVICE_FILE}"
        )
    changed = previous != content
    # Restart even unchanged units: the manifest is read only at startup.
    name = os.path.basename(WEB_PANEL_SERVICE_FILE)
    replace_units({name: content}, activate=(name,),
                  unit_dir=os.path.dirname(WEB_PANEL_SERVICE_FILE), verify=_verify_service_socket)
    return changed


def _configure_audit_exporter(
    service_gid: int,
    *,
    audit_applicable: bool | None = None,
) -> bool:
    """Install the root-only audit snapshot exporter and refresh timer."""

    audit_env = (
        f"Environment=BASALTWATER_AUDIT_APPLICABLE={'1' if audit_applicable else '0'}\n"
        if audit_applicable is not None
        else ""
    )
    service_content = f"""{_SERVICE_MARKER}
[Unit]
Description=basaltwater web panel audit snapshot
After=auditd.service

[Service]
Type=oneshot
User=root
Group={service_gid}
UMask=0027
{audit_env}ExecStart=/usr/bin/python3 {WEB_PANEL_AUDIT_SCRIPT} --output {WEB_PANEL_AUDIT_SNAPSHOT}
{recorder_lines("basaltwater-web-panel-audit")}NoNewPrivileges=true
PrivateDevices=true
PrivateTmp=true
ProtectHome=true
ProtectSystem=strict
ReadWritePaths={WEB_PANEL_AUDIT_DIR}
ProtectControlGroups=true
ProtectKernelModules=true
ProtectKernelTunables=true
LockPersonality=true
RestrictAddressFamilies=AF_UNIX AF_NETLINK
RestrictSUIDSGID=true
StandardOutput=null
StandardError=journal
"""
    timer_content = f"""{_SERVICE_MARKER}
[Unit]
Description=Refresh the basaltwater web panel audit snapshot

[Timer]
OnBootSec=2min
# Keep a deadline when a completed exporter was unloaded before timer restart.
OnActiveSec=5min
OnUnitActiveSec=5min
AccuracySec=30s
RandomizedDelaySec=30s
Persistent=true

[Install]
WantedBy=timers.target
"""
    desired = {
        WEB_PANEL_AUDIT_SERVICE_FILE: service_content,
        WEB_PANEL_AUDIT_TIMER_FILE: timer_content,
    }
    previous: dict[str, str | None] = {}
    for path in desired:
        validate_filesystem_path(path, must_exist=False)
        if os.path.lexists(path) and (
            os.path.islink(path) or not os.path.isfile(path)
        ):
            raise RuntimeError(f"Refusing unmanaged web panel audit unit: {path}")
        try:
            with open(path, encoding="utf-8") as file_obj:
                previous[path] = file_obj.read()
        except FileNotFoundError:
            previous[path] = None
        if previous[path] is not None and _SERVICE_MARKER not in previous[path]:
            raise RuntimeError(f"Refusing unmanaged web panel audit unit: {path}")

    changed = any(previous[path] != content for path, content in desired.items())
    unit_dir = os.path.dirname(WEB_PANEL_AUDIT_SERVICE_FILE)
    if os.path.dirname(WEB_PANEL_AUDIT_TIMER_FILE) != unit_dir:
        raise ValueError("Audit units must share their recovery directory")
    timer = os.path.basename(WEB_PANEL_AUDIT_TIMER_FILE)
    service = os.path.basename(WEB_PANEL_AUDIT_SERVICE_FILE)
    replace_units({os.path.basename(path): content for path, content in desired.items()},
                  activate=(timer,), deactivate=(timer,), start_once=(service,), unit_dir=unit_dir)
    return changed


def _preflight_web_panel_removal() -> tuple[str | None, bool]:
    from common.proxmox_web_panel_steps import preflight_proxmox_snapshot, proxmox_snapshot_present

    if proxmox_snapshot_present():
        preflight_proxmox_snapshot()
    if os.path.lexists(WEB_PANEL_SERVICE_FILE):
        if os.path.islink(WEB_PANEL_SERVICE_FILE) or not os.path.isfile(
            WEB_PANEL_SERVICE_FILE
        ):
            raise RuntimeError(
                f"Refusing unmanaged web panel service: {WEB_PANEL_SERVICE_FILE}"
            )
        with open(WEB_PANEL_SERVICE_FILE, encoding="utf-8") as file_obj:
            service_content = file_obj.read()
        if not _is_managed_service(service_content):
            raise RuntimeError(
                f"Refusing unmanaged web panel service: {WEB_PANEL_SERVICE_FILE}"
            )

    nginx_content = None
    if os.path.lexists(WEB_PANEL_NGINX_SITE):
        if os.path.islink(WEB_PANEL_NGINX_SITE) or not os.path.isfile(
            WEB_PANEL_NGINX_SITE
        ):
            raise RuntimeError(
                f"Refusing unmanaged web panel Nginx site: {WEB_PANEL_NGINX_SITE}"
            )
        with open(WEB_PANEL_NGINX_SITE, encoding="utf-8") as file_obj:
            nginx_content = file_obj.read()
        if _NGINX_MARKER not in nginx_content:
            raise RuntimeError(
                f"Refusing unmanaged web panel Nginx site: {WEB_PANEL_NGINX_SITE}"
            )

    link_exists = os.path.lexists(WEB_PANEL_NGINX_LINK)
    if link_exists and not (
        nginx_content is not None
        and os.path.islink(WEB_PANEL_NGINX_LINK)
        and os.path.realpath(WEB_PANEL_NGINX_LINK) == WEB_PANEL_NGINX_SITE
    ):
        raise RuntimeError(
            f"Refusing unmanaged web panel Nginx link: {WEB_PANEL_NGINX_LINK}"
        )

    if os.path.lexists(WEB_PANEL_CONFIG_DIR) and (
        os.path.islink(WEB_PANEL_CONFIG_DIR)
        or not os.path.isdir(WEB_PANEL_CONFIG_DIR)
    ):
        raise RuntimeError(
            f"Refusing unsafe web panel config path: {WEB_PANEL_CONFIG_DIR}"
        )
    for path in (WEB_PANEL_MANIFEST, WEB_PANEL_AUTH_FILE):
        if os.path.lexists(path) and (
            os.path.islink(path) or not os.path.isfile(path)
        ):
            raise RuntimeError(f"Refusing unsafe web panel file: {path}")
    for path in (
        WEB_PANEL_AUDIT_SERVICE_FILE,
        WEB_PANEL_AUDIT_TIMER_FILE,
    ):
        if os.path.lexists(path):
            if os.path.islink(path) or not os.path.isfile(path):
                raise RuntimeError(f"Refusing unmanaged web panel audit unit: {path}")
            with open(path, encoding="utf-8") as file_obj:
                if _SERVICE_MARKER not in file_obj.read():
                    raise RuntimeError(f"Refusing unmanaged web panel audit unit: {path}")
    for path in (
        WEB_PANEL_DATA_DIR,
        WEB_PANEL_AUDIT_DIR,
        WEB_PANEL_NOTIFICATION_DIR,
    ):
        if os.path.lexists(path) and (
            os.path.islink(path) or not os.path.isdir(path)
        ):
            raise RuntimeError(f"Refusing unsafe web panel data path: {path}")
    for path in (
        WEB_PANEL_INGEST_TOKEN,
        WEB_PANEL_AUDIT_SNAPSHOT,
        os.path.join(WEB_PANEL_AUDIT_DIR, "storage.json"),
        os.path.join(WEB_PANEL_AUDIT_DIR, "storage-findings.sqlite3"),
        WEB_PANEL_NOTIFICATION_LOG,
        notification_acknowledgments_path(WEB_PANEL_NOTIFICATION_LOG),
    ):
        if os.path.lexists(path) and (
            os.path.islink(path) or not os.path.isfile(path)
        ):
            raise RuntimeError(f"Refusing unsafe web panel event file: {path}")
    return nginx_content, link_exists


def _remove_nginx_site(nginx_content: str | None, link_exists: bool) -> None:
    if nginx_content is None and not link_exists:
        return
    if link_exists:
        os.unlink(WEB_PANEL_NGINX_LINK)
    if nginx_content is not None:
        os.unlink(WEB_PANEL_NGINX_SITE)
    if not shutil.which("nginx"):
        return
    try:
        validation = run("nginx -t", check=False, capture_output=True)
        if validation.returncode != 0:
            raise RuntimeError("Nginx is invalid after removing the web panel")
        run("systemctl reload nginx", check=True)
    except Exception:
        if nginx_content is not None:
            write_text_atomic(WEB_PANEL_NGINX_SITE, nginx_content, mode=0o644)
        if link_exists and not os.path.lexists(WEB_PANEL_NGINX_LINK):
            os.symlink(WEB_PANEL_NGINX_SITE, WEB_PANEL_NGINX_LINK)
        try:
            rollback_validation = run("nginx -t", check=False, capture_output=True)
            if rollback_validation.returncode == 0:
                run("systemctl reload nginx", check=False)
        except Exception:
            pass
        raise


def _missing_panel_unit_needs_stop(unit: str) -> bool:
    """Distinguish an absent unit from a live unit whose file was unlinked."""
    result = run(
        ["systemctl", "show", unit,
         "--property=LoadState,ActiveState,UnitFileState", "--no-pager"],
        check=True, capture_output=True,
    )
    state = dict(line.split("=", 1) for line in (result.stdout or "").splitlines() if "=" in line)
    if (not {"LoadState", "ActiveState", "UnitFileState"} <= state.keys()
            or state["LoadState"] not in {"loaded", "not-found"}
            or not state["ActiveState"]):
        raise RuntimeError(f"Cannot inspect web panel unit before removal: {unit}")
    return not (state["LoadState"] == "not-found"
                and state["ActiveState"] == "inactive"
                and state["UnitFileState"] == "")


def remove_web_panel() -> None:
    """Remove the panel, authentication data, and public Nginx listener."""

    unit_dir = os.path.dirname(WEB_PANEL_SERVICE_FILE)
    if any(os.path.dirname(path) != unit_dir for path in (
        WEB_PANEL_AUDIT_SERVICE_FILE, WEB_PANEL_AUDIT_TIMER_FILE,
    )):
        raise ValueError("Panel units must share their recovery directory")
    with unit_ownership(unit_dir) as owner:
        _remove_web_panel(owner)


def _remove_web_panel(owner: UnitOwnership) -> None:
    """Keep the unit owner through preflight, nested removals and data cleanup."""
    nginx_content, link_exists = _preflight_web_panel_removal()
    recovery_units = _recovery_units(owner.unit_dir)
    from desktop.guacamole_steps import preflight_configuration, preflight_units, remove_guacamole

    preflight_units()
    preflight_configuration()
    from web.github_runner_registration_steps import preflight_registration_units, remove_registration_service

    preflight_registration_units()
    # Stop activators before their writer, and retain every unit and data file
    # until all panel-owned stops succeed. A refused stop must not turn a live
    # service into an installation with missing configuration or event storage.
    audit_present = any(os.path.exists(path) for path in (
        WEB_PANEL_AUDIT_TIMER_FILE, WEB_PANEL_AUDIT_SERVICE_FILE,
        WEB_PANEL_AUDIT_SNAPSHOT, os.path.join(WEB_PANEL_AUDIT_DIR, "storage.json"),
        os.path.join(WEB_PANEL_AUDIT_DIR, "storage-findings.sqlite3"),
    ))
    panel_present = any(os.path.exists(path) for path in (
        WEB_PANEL_SERVICE_FILE, WEB_PANEL_MANIFEST, WEB_PANEL_AUTH_FILE,
    ))
    for present, path, unit, command in (
        (audit_present, WEB_PANEL_AUDIT_TIMER_FILE, f"{WEB_PANEL_AUDIT_SERVICE_NAME}.timer",
         f"systemctl disable --now {WEB_PANEL_AUDIT_SERVICE_NAME}.timer"),
        (audit_present, WEB_PANEL_AUDIT_SERVICE_FILE, f"{WEB_PANEL_AUDIT_SERVICE_NAME}.service",
         f"systemctl stop {WEB_PANEL_AUDIT_SERVICE_NAME}.service"),
        (panel_present, WEB_PANEL_SERVICE_FILE, f"{WEB_PANEL_SERVICE_NAME}.service",
         f"systemctl disable --now {WEB_PANEL_SERVICE_NAME}.service"),
    ):
        if present and (os.path.exists(path) or _missing_panel_unit_needs_stop(unit)):
            run(command, check=True)
    _remove_nginx_site(nginx_content, link_exists)
    remove_units(recovery_units, owner=owner)
    from common.proxmox_web_panel_steps import remove_proxmox_snapshot

    remove_proxmox_snapshot(unit_owner=owner)
    remove_guacamole(unit_owner=owner)
    remove_registration_service(unit_owner=owner)
    units_changed = False
    for path in (WEB_PANEL_SERVICE_FILE, WEB_PANEL_AUDIT_SERVICE_FILE,
                 WEB_PANEL_AUDIT_TIMER_FILE):
        try:
            os.remove(path)
            units_changed = True
        except FileNotFoundError:
            pass
    if units_changed:
        run("systemctl daemon-reload", check=True)
    for path in (
        WEB_PANEL_MANIFEST,
        WEB_PANEL_AUTH_FILE,
        WEB_PANEL_INGEST_TOKEN,
    ):
        if os.path.lexists(path):
            os.remove(path)
    if os.path.lexists(WEB_PANEL_CONFIG_DIR):
        try:
            os.rmdir(WEB_PANEL_CONFIG_DIR)
        except OSError:
            pass
    for path in (WEB_PANEL_AUDIT_SNAPSHOT,
                 os.path.join(WEB_PANEL_AUDIT_DIR, "storage.json"),
                 os.path.join(WEB_PANEL_AUDIT_DIR, "storage-findings.sqlite3"),
                 WEB_PANEL_NOTIFICATION_LOG,
                 notification_acknowledgments_path(WEB_PANEL_NOTIFICATION_LOG)):
        try:
            os.remove(path)
        except FileNotFoundError:
            pass
    for path in (
        WEB_PANEL_AUDIT_DIR,
        WEB_PANEL_NOTIFICATION_DIR,
        WEB_PANEL_DATA_DIR,
    ):
        try:
            os.rmdir(path)
        except OSError:
            pass
    remove_nginx_auth_failure_ban("web-panel")
    print("  ✓ Web panel removed")


def configure_web_panel(config: SetupConfig) -> None:
    """Install, update, or remove the optional web panel."""

    from lib.guacamole_config import validate_guacamole_settings

    validate_guacamole_settings(config)

    if is_dry_run():
        action = "remove" if config.disable_web_panel else "configure"
        print(f"  [DRY-RUN] Would {action} the web panel")
        return
    if config.disable_web_panel:
        if config.system_type == "server_proxmox":
            from common.proxmox_web_panel_steps import preflight_proxmox_panel_nginx

            preflight_proxmox_panel_nginx()
        remove_web_panel()
        if config.system_type == "server_proxmox":
            from common.proxmox_web_panel_steps import remove_proxmox_panel_nginx
            from security.proxmox_web_panel_firewall import remove_proxmox_web_panel_firewall

            remove_proxmox_web_panel_firewall()
            remove_proxmox_panel_nginx()
        return
    if config.web_panel_port is None:
        return

    from desktop.guacamole_steps import preflight_configuration, preflight_units

    preflight_units()
    preflight_configuration()

    from common.godot_web_steps import (
        configure_internal_web_host,
        configure_internal_web_tls,
        discover_local_web_identities,
        identities_for_config,
        validate_web_identities,
    )

    from lib.headscale.client import magic_dns_name
    from lib.headscale.machine_certificate import installed as installed_public_certificate

    if config.system_type == "server_proxmox":
        from common.proxmox_web_panel_steps import preflight_proxmox_panel_nginx, preflight_proxmox_snapshot

        preflight_proxmox_panel_nginx()
        preflight_proxmox_snapshot()
    http2 = _ensure_nginx(https=bool(config.enable_ssl))
    if config.t3_panel_pairing and not install_package("qrencode", "qrencode", "apt-get install -y -qq qrencode"):
        print("  ⚠ T3 Code pairing links will have no QR code")
    if config.system_type == "server_proxmox":
        from common.proxmox_web_panel_steps import configure_proxmox_panel_nginx

        configure_proxmox_panel_nginx()
    discovered = discover_local_web_identities()
    identities = validate_web_identities(
        [*identities_for_config(config.host, config.system_hostname), *discovered]
    )
    cert_path = None
    key_path = None
    tls_changed = False
    local_ca = False
    if config.enable_ssl:
        if config.system_type == "server_proxmox":
            cert_path, key_path, local_ca, tls_changed = configure_internal_web_tls(identities)
        else:
            _base_url, local_ca, cert_path, key_path, tls_changed = configure_internal_web_host(
                identities,
                [config.username],
                config.effective_access_sources(),
                configure_static_site=True,
                install_utility=True,
            )

    auth_changed, previous_auth = _install_auth_file(config.username)
    try:
        account = _ensure_web_panel_service_account(config)
        ingest_enabled = config.web_panel_notification_ingest is True
        _ensure_event_storage(account.pw_name)
        _validate_ingest_token_path()
        if ingest_enabled:
            _install_ingest_token(True, account.pw_gid)
        public_name = installed_public_certificate() if config.enable_ssl else None
        manifest = build_web_panel_manifest(config, identities, magic_dns_name(), public_name and public_name["name"])
        if config.system_type == "server_proxmox" and config.enable_ssl:
            manifest["certificate_trust"] = {"certificate": cert_path, "local_ca": local_ca}
        os.makedirs(WEB_PANEL_CONFIG_DIR, mode=0o750, exist_ok=True)
        manifest_bytes = (
            json.dumps(manifest, indent=2, sort_keys=True, allow_nan=False) + "\n"
        ).encode("utf-8")
        manifest_unchanged = False
        if os.path.isfile(WEB_PANEL_MANIFEST) and not os.path.islink(WEB_PANEL_MANIFEST):
            try:
                manifest_stat = os.stat(WEB_PANEL_MANIFEST)
                if stat.S_IMODE(manifest_stat.st_mode) == 0o644:
                    with open(WEB_PANEL_MANIFEST, "rb") as manifest_file:
                        manifest_unchanged = manifest_file.read() == manifest_bytes
            except OSError:
                manifest_unchanged = False
        if not manifest_unchanged:
            write_json_atomic(WEB_PANEL_MANIFEST, manifest, mode=0o644, sort_keys=True)
        _configure_audit_exporter(
            account.pw_gid,
            audit_applicable=can_manage_auditd(config.machine_type, config.system_type),
        )
        if config.system_type == "server_proxmox":
            from common.proxmox_web_panel_steps import configure_proxmox_snapshot

            configure_proxmox_snapshot(account.pw_gid)
        runner_registration_enabled = config.enable_ssl and (
            config.system_type == GITHUB_RUNNER_PROFILE or config.enable_github_runner
        )
        if runner_registration_enabled:
            from web.github_runner_registration_steps import configure_registration_service

            configure_registration_service(account)
        if config.system_type != "server_proxmox":
            _configure_recovery_service(account)
        _configure_service(config, account.pw_dir)
        if config.guacamole:
            from desktop.guacamole_steps import configure_guacamole

            configure_guacamole(config, identities)
        nginx_changed = _write_nginx_site(
            render_web_panel_nginx(
                identities,
                config.web_panel_port,
                cert_path=cert_path,
                key_path=key_path,
                http2=http2,
                notification_ingest=ingest_enabled,
                guacamole=config.guacamole is True,
                github_runner_registration=runner_registration_enabled,
                ca_https_download=config.system_type == "server_proxmox",
                approvals=integrated_approvals(config),
                public_name=public_name,
            )
        )
        if not ingest_enabled:
            # Retain an existing token until both the application and its public
            # route have stopped accepting it, so an interrupted setup does not
            # break a still-running endpoint.
            _install_ingest_token(False, account.pw_gid)
        if not config.guacamole:
            from desktop.guacamole_steps import remove_guacamole

            remove_guacamole()
        if not runner_registration_enabled:
            from web.github_runner_registration_steps import remove_registration_service

            remove_registration_service()
    except Exception:
        if auth_changed:
            _restore_auth_file(previous_auth)
        raise
    if (auth_changed or tls_changed) and not nginx_changed:
        run("systemctl reload nginx", check=True)
    configure_nginx_auth_failure_ban(
        "web-panel", WEB_PANEL_AUTH_FAILURE_LOG, port=config.web_panel_port
    )
    if config.system_type == "server_proxmox":
        from security.proxmox_web_panel_firewall import configure_proxmox_web_panel_firewall

        configure_proxmox_web_panel_firewall(config)
    scheme = "https" if config.enable_ssl else "http"
    host = _preferred_host(config, identities)
    print(
        "  ✓ Web panel: "
        + _http_url(host, config.web_panel_port, scheme)
    )
    if manifest.get("remote_host"):
        print("  ✓ Web panel over Tailscale: " + _http_url(manifest["remote_host"], config.web_panel_port, scheme))
        if manifest.get("public_name"):
            print("  ✓ Web panel certificate over Tailscale: public")
    if local_ca:
        from common.godot_web_steps import GODOT_WEB_CA_DOWNLOAD

        # Setup output is a trusted channel; the summary repeats this for enrollment.
        try:
            with open(GODOT_WEB_CA_DOWNLOAD, "rb") as file_obj:
                print(f"  ✓ Web panel CA SHA-256: {hashlib.sha256(file_obj.read()).hexdigest()}")
        except OSError:
            pass
    if config.web_panel_notification_ingest is True:
        print(
            "  ✓ Notification ingest: "
            f"{WEB_PANEL_NOTIFICATION_ENDPOINT} (token: {WEB_PANEL_INGEST_TOKEN})"
        )


__all__ = [
    "build_web_panel_manifest",
    "configure_web_panel",
    "web_panel_url",
    "remove_web_panel",
    "render_web_panel_nginx",
]

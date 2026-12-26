"""Read T3 service health and hand off to its native workspace."""

from __future__ import annotations

from datetime import datetime, timezone
from html import escape
import ipaddress
import os
import shutil
import subprocess
import time
from typing import Any
from urllib.parse import urlencode, urlsplit

from common.service_tools.device_pairing_service import PairingState, T3_CONNECT_GUIDANCE
from common.service_tools.web_panel_agent_hub import agent_document
from common.service_tools.web_panel_diagnostics import _bounded_command
from common.service_tools.web_panel_status import Reading, StatusBusy, StatusCache
from common.service_tools.web_panel_templates import render_heading
from lib.t3code_runtime import read_t3_running_version
from lib.validation import validate_filesystem_path, validate_network_ip, validate_no_control_characters
from lib.validators import validate_host


_UNIT = "t3code.service"
_HEALTH_CACHE_SECONDS = 30
PAIRING_PAGE = "/t3/devices"
PAIRING_ACTION = "/actions/t3/pair"
PAIRING_MAX_BYTES = 1024


def _workspace_route(services: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Use only an unambiguous, discovered T3 HTTPS root."""
    routes = {}
    for service in services:
        if service.get("application") != "t3code":
            continue
        url = service.get("url")
        if not isinstance(url, str) or len(url) > 2048:
            continue
        try:
            validate_no_control_characters(url, "T3 Code URL")
            parsed = urlsplit(url)
            port = parsed.port
            host = parsed.hostname or ""
            if ":" in host:
                validate_network_ip(host)
            elif not validate_host(host):
                continue
        except ValueError:
            continue
        if (parsed.scheme == "https" and parsed.username is None
                and parsed.password is None and parsed.path in {"", "/"}
                and not parsed.query and not parsed.fragment and "?" not in url and "#" not in url
                and "\\" not in url and not any(character.isspace() for character in url)
                and (port is None or 1 <= port <= 65535)):
            canonical = url.rstrip("/") + "/"
            routes[canonical] = {**service, "url": canonical}
    return next(iter(routes.values())) if len(routes) == 1 else None


def _fresh_workspace_route(web: Reading) -> dict[str, Any] | None:
    if web.failed or web.observed_at is None or not 0 <= time.time() - web.observed_at <= 180:
        return None
    return _workspace_route(web.value or [])


def pairing_route(forwards: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Validate a fresh gateway observation before issuing a native link."""
    route = _workspace_route(forwards)
    if route and route.get("description") == "live" and _running_version(route.get("upstream")):
        return route
    return None


def panel_pairing_state(home: str) -> PairingState:
    """Use the helper installed with T3 Code under the panel's own account."""
    command = os.path.join(home, ".local", "bin", "t3code-pair")
    validate_filesystem_path(command)
    return PairingState({"t3code": {
        "command": [command, "--json"],
        "base_url_flag": "--base-url",
        "expected_upstream_flag": "--expected-upstream",
        "url_field": "pairUrl",
        "expires_field": "expiresAt",
    }})


def render_devices(
    state: Any, style: str, route: dict[str, Any] | None, *,
    local_browser: bool = False, error: str = "", pairing: tuple[str, str] | None = None, device: str = "",
) -> str:
    host_only = route is not None and route.get("access_scope") == "host"
    can_open = route is not None and (not host_only or local_browser)
    host = urlsplit(route["url"]).hostname if route else None
    remote = state.manifest.get("remote_host")
    public = state.manifest.get("public_name")
    offer_remote = bool(remote and can_open and not host_only and host != remote)
    if pairing is not None:
        url, expires = (escape(value, quote=True) for value in pairing)
        if device == "browser":
            action = (f'<a class="refresh-link" href="{url}" rel="noreferrer">'
                      'Open and pair T3 Code ↗</a>')
        else:
            code = _qr_code(pairing[0])
            action = (f'<p class="t3-phone-link"><a href="{escape(_phone_app_link(pairing[0]), quote=True)}" '
                      'rel="noreferrer">Open in the T3 Code app on this phone</a></p>' +
                      ('<p>Scan this code with a phone, or copy the link into the T3 Code app on the device you want to pair.</p>'
                       f'<div class="t3-pairing-code" role="img" aria-label="QR code of the pairing link">{code}</div>' if code else
                       '<p>Copy this link into the T3 Code app on the device you want to pair.</p>') +
                      ('<p class="agent-help">The device needs Tailscale, joined to your network.</p>' if device == "remote" else "") +
                      '<label for="t3-pairing-link">One-time pairing link</label>'
                      f'<textarea id="t3-pairing-link" rows="3" readonly>{url}</textarea>')
        content = ('<section class="card agent-panel" aria-labelledby="t3-link-heading">'
                   '<h2 id="t3-link-heading">Pairing link ready</h2>' + action +
                   f'<p class="agent-help">Expires {expires}. Use once to grant access to this environment.</p>'
                   f'<a class="refresh-link" href="{PAIRING_PAGE}">Back to device pairing</a></section>')
    else:
        notice = f'<p class="empty" role="alert">{escape(error)}</p>' if error else ""
        if route is None:
            action = ('<p>The managed T3 HTTPS route is unavailable. '
                      'Check the gateway and '
                      f'<a href="/logs?service={_UNIT}">T3 service diagnostics</a>, then reload this page.</p>')
        elif not can_open:
            action = ('<p>The T3 HTTPS route is host-only. Open the HTTPS panel at its loopback address '
                      'on the host to pair a local browser, or use T3 Connect from another device.</p>')
        else:
            csrf = escape(state.csrf_token, quote=True)
            nonce = escape(state.t3_pairing.new_nonce(), quote=True)
            scope = ('<p class="agent-help">This route is reachable from the host only.</p>'
                     if host_only else ('' if public and host == public else
                     '<p class="agent-help">The device must reach the T3 HTTPS address and '
                     '<a href="/#trust-heading">trust its certificate</a>.</p>') + _address_help(host, remote, public))
            other = ('' if host_only else
                     '<button type="submit" name="device" value="other">Pair another device</button>')
            action = (scope + f'<form method="post" action="{PAIRING_ACTION}">'
                      f'<input type="hidden" name="csrf" value="{csrf}">'
                      f'<input type="hidden" name="nonce" value="{nonce}">'
                      '<div class="t3-pairing-actions">'
                      '<button type="submit" name="device" value="browser">Pair this browser</button>' +
                      other + ('<button type="submit" name="device" value="remote">Pair a device with Tailscale</button>'
                               if offer_remote else "") + '</div></form>')
        content = ('<section class="card agent-panel" aria-labelledby="t3-pair-heading">'
                   '<h2 id="t3-pair-heading">Pair a device</h2>' + notice + action + '</section>')
    destination = (
        f'<p><a class="refresh-link" href="{escape(route["url"], quote=True)}" '
        'target="_blank" rel="noopener noreferrer">Open T3 Code ↗</a></p>' if can_open else ""
    )
    content += ('<section class="card agent-panel" aria-labelledby="t3-connect-heading">'
                '<h2 id="t3-connect-heading">T3 Connect</h2>' + destination +
                T3_CONNECT_GUIDANCE + '</section>')
    return agent_document(
        state, style + """
.t3-pairing-actions { display:flex; flex-wrap:wrap; gap:8px; }
.t3-pairing-actions button { min-height:44px; max-width:100%; padding:8px 14px; font:inherit;
  color:var(--accent); background:var(--panel); border:1px solid var(--accent); border-radius:8px; }
.t3-pairing-actions button:first-child { color:var(--panel); background:var(--accent); }
.t3-pairing-code { width:min(100%, 15rem); margin:12px 0; padding:8px; background:#fff; border-radius:8px; }
.t3-pairing-code svg { display:block; width:100%; height:auto; }
.t3-phone-link { display:none; }
@media (pointer:coarse) { .t3-phone-link { display:block; } }
.t3-phone-link a { display:block; padding:12px 14px; text-align:center; text-decoration:none;
  color:var(--panel); background:var(--accent); border-radius:8px; }
#t3-pairing-link { display:block; width:100%; max-width:42rem; margin:6px 0;
  padding:8px; font:inherit; color:var(--text); background:var(--panel);
  border:1px solid var(--line); border-radius:8px; }
""", title="T3 Code devices", current="t3", content=content,
        description="Create a one-time link to enroll a browser or app.",
    )


def _phone_app_link(url: str) -> str:
    """Open the phone app's own pairing form, filled in; its owner still confirms there."""
    return "t3code://connections/new?" + urlencode({"pairingUrl": url})


def _address_help(host: str | None, remote: str | None, public: str | None = None) -> str:
    """Say where links from this page work, once this machine has a Tailscale name."""
    if not remote:
        return ""
    name = f"<code>{escape(remote)}</code>"
    if host == remote:
        return f'<p class="agent-help">Links use {name}. They work on any network, on devices with Tailscale.' + (
            " There is no certificate to install." if public == remote else "") + "</p>"
    return (f'<p class="agent-help">Links use <code>{escape(host or "")}</code> and work on this network. '
            f'“Pair a device with Tailscale” uses {name}, which works everywhere'
            + (" and needs no certificate installation.</p>" if public == remote else ".</p>"))


def _qr_code(url: str) -> str:
    """Draw a link that carries a one-time credential; it leaves only by stdin."""
    command = shutil.which("qrencode")
    if command is None:
        return ""
    try:
        result = subprocess.run([command, "--type=SVG", "--output=-", "--margin=2", "--svg-path"], input=url.encode(),
                                capture_output=True, timeout=5, check=True)
        image = result.stdout.decode("ascii")
        return image[image.index("<svg "):image.index("</svg>") + len("</svg>")]
    except (OSError, ValueError, subprocess.SubprocessError):
        return ""


def _running_version(upstream: str | None) -> str | None:
    if not isinstance(upstream, str):
        return None
    try:
        parsed = urlsplit(upstream)
        address = ipaddress.ip_address(parsed.hostname or "")
        port = parsed.port
    except ValueError:
        return None
    authority = f"[{address}]:{port}" if address.version == 6 else f"{address}:{port}"
    if not address.is_loopback or not port or upstream != "http://" + authority:
        return None
    return read_t3_running_version(str(address), port)


def _collect_health(upstream: str | None) -> tuple[str, str | None, str | None]:
    output, issue = _bounded_command(
        ["systemctl", "--user", "show", _UNIT, "--property=Id,LoadState,ActiveState", "--no-pager"],
        timeout=2, max_bytes=2048,
    )
    fields = dict(line.split("=", 1) for line in output.splitlines() if "=" in line)
    if issue or fields.get("Id") != _UNIT:
        raise RuntimeError("T3 user service status unavailable")
    load = fields.get("LoadState")
    if load in {"not-found", "masked"}:
        return load, None, upstream
    if load != "loaded":
        raise RuntimeError("T3 user service status unavailable")
    active = fields.get("ActiveState", "")
    return active, _running_version(upstream) if active == "active" else None, upstream


def _checked_at(label: str, observed_at: float | None) -> str:
    if observed_at is None:
        return ""
    observed = datetime.fromtimestamp(observed_at, timezone.utc)
    return (f'<span>{label} <time datetime="{observed.isoformat()}">'
            f'{observed:%Y-%m-%d %H:%M UTC}</time></span>')


def render_dashboard(cache: StatusCache, web: Reading, *, pairing_available: bool = False) -> str:
    """Render a page-load snapshot using the dashboard's shared gateway discovery."""
    route = _fresh_workspace_route(web)
    upstream = route.get("upstream") if route else None
    try:
        health = cache.read("t3-dashboard", _HEALTH_CACHE_SECONDS, lambda: _collect_health(upstream))
    except StatusBusy:
        health = Reading(None, None, True)
    service, version, observed_upstream = health.value or ("", None, None)
    if health.failed or health.observed_at is None or not 0 <= time.time() - health.observed_at <= 90:
        service, version = "", None
    if upstream != observed_upstream:
        version = None
    service_label, service_tone = {
        "active": ("Running", "ready"),
        "inactive": ("Stopped", "attention"),
        "failed": ("Failed", "unavailable"),
        "activating": ("Starting", "attention"),
        "deactivating": ("Stopping", "attention"),
        "reloading": ("Reloading", "attention"),
        "masked": ("Masked", "unavailable"),
        "not-found": ("Unit missing", "unavailable"),
    }.get(service, ("Unavailable", "unchecked"))
    route_label, route_tone = {
        "ready": ("Upstream responding", "ready"),
        "unavailable": ("Upstream not responding", "unavailable"),
    }.get(route.get("status") if route else None,
          ("Readiness not reported", "unchecked") if route else ("Address unavailable", "unchecked"))
    route_origin = '<span class="card-description">TCP check from this host</span>' if route_tone != "unchecked" else ""
    host_only = route is not None and route.get("access_scope") == "host"
    scope = '<span class="card-description">Host-only address</span>' if host_only else ""
    open_action = (
        f'<a class="refresh-link" href="{escape(route["url"], quote=True)}" '
        'target="_blank" rel="noopener noreferrer">Open T3 Code ↗</a>'
        if route and not (host_only and pairing_available) else ""
    )
    help_action = ""
    if pairing_available:
        label = "T3 access" if host_only else "Pair a device"
        help_action = f'<a class="refresh-link" href="{PAIRING_PAGE}">{label}</a>'
    elif route_tone != "ready":
        help_action = '<a class="refresh-link" href="/agents?view=t3">T3 access help</a>'
    observed = _checked_at("Last service check", health.observed_at) + _checked_at("Last route check", web.observed_at)
    return f'''<section aria-labelledby="t3-health-heading">
<div class="section-heading">{render_heading("T3 Code", "service-status", heading_id="t3-health-heading")}</div>
<div class="card tone-workspace">
<div class="service-detail"><strong>Service</strong><span class="card-status {service_tone}">{service_label}</span></div>
<div class="service-detail"><strong>Running version</strong><span>{escape(version or "Unavailable")}</span></div>
<div class="service-detail"><strong>HTTPS route</strong><span class="card-status {route_tone}">{route_label}</span>{route_origin}{scope}</div>
<div class="service-detail card-description">{observed}</div>
<div class="service-detail">{open_action}<a class="refresh-link" href="/logs?service={_UNIT}">T3 service diagnostics</a>{help_action}</div>
</div></section>'''


def render_workspace(state: Any, *, compact: bool = False) -> str:
    """Keep coding, schedules and updates in the native T3 interface."""

    if not state.features().t3:
        return ""
    route = _fresh_workspace_route(state.web_services())
    host_only = route is not None and route.get("access_scope") == "host"
    pairing_available = state.credential_transport_available()
    if route is None:
        action = ('<p class="empty">The T3 HTTPS address is unavailable. Check the gateway routes on the host '
                  'or open your existing T3 Connect connection.</p>')
    elif host_only and pairing_available:
        action = '<p class="agent-help">The HTTPS route is host-only. Use T3 Connect from another device.</p>'
    else:
        action = (f'<a class="refresh-link agent-primary" href="{escape(route["url"], quote=True)}" '
                  'target="_blank" rel="noopener noreferrer">Open T3 Code ↗</a>')
    label = "T3 access" if host_only else "Pair a device"
    pairing = (f'<a class="refresh-link" href="{PAIRING_PAGE}">{label}</a>' if pairing_available else
               '<p class="agent-help">Open the panel over HTTPS to pair a device.</p>')
    heading = ('<section class="agent-panel t3-workspace" aria-labelledby="t3-workspace-heading">'
               '<h2 id="t3-workspace-heading">Coding workspace</h2>')
    if compact:
        return heading + action + pairing + '</section>'
    details = ('<p class="agent-help">Manage T3 updates in its environment settings. '
               'Sign in or pair through T3 when requested.</p>')
    if state.features().prompts:
        details += ('<p class="agent-help">Independent tasks retain Basaltwater’s run limits, '
                    'host operations and execution receipts. Existing tasks and history stay here.</p>')
    return (heading + '<p>Use T3 Code for coding conversations, provider selection, goals, worktrees, '
            'schedules, pull requests and browser preview.</p>' + action + pairing + details + '</section>')

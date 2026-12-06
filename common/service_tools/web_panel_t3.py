"""Read T3 service health and hand off to its native workspace."""

from __future__ import annotations

from datetime import datetime, timezone
from html import escape
import time
from typing import Any
from urllib.parse import urlsplit

from common.service_tools.web_panel_diagnostics import _bounded_command
from common.service_tools.web_panel_status import Reading, StatusBusy, StatusCache
from common.service_tools.web_panel_templates import render_heading
from lib.local_http import read_loopback_json
from lib.t3code_runtime import is_t3_service_version
from lib.validation import validate_network_ip, validate_no_control_characters
from lib.validators import validate_host


_UNIT = "t3code.service"
_HEALTH_CACHE_SECONDS = 30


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


def workspace_url(state: Any) -> str | None:
    if not state.features().t3:
        return None
    route = _workspace_route(state.web_services().value or [])
    return route["url"] if route else None


def _running_version(upstream: str | None) -> str | None:
    if not upstream:
        return None
    try:
        parsed = urlsplit(upstream)
        host, port = parsed.hostname, parsed.port
    except ValueError:
        return None
    if (parsed.scheme != "http" or host not in {"127.0.0.1", "::1"} or not port
            or parsed.netloc != (f"[{host}]:{port}" if host == "::1" else f"{host}:{port}")
            or parsed.path or parsed.query or parsed.fragment):
        return None
    descriptor = read_loopback_json(
        host, port, "/.well-known/t3/environment", timeout=1, max_bytes=8192,
    )
    if not isinstance(descriptor, dict) or not isinstance(descriptor.get("environmentId"), str):
        return None
    version = descriptor.get("serverVersion")
    return version if isinstance(version, str) and len(version) <= 80 and is_t3_service_version(version) else None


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


def render_dashboard(cache: StatusCache, web: Reading) -> str:
    """Render a page-load snapshot using the dashboard's shared gateway discovery."""
    now = time.time()
    route = (
        _workspace_route(web.value or [])
        if not web.failed and web.observed_at is not None and 0 <= now - web.observed_at <= 180 else None
    )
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
    host_only = '<span class="card-description">Host-only address</span>' if route and route.get("access_scope") == "host" else ""
    open_action = (
        f'<a class="refresh-link" href="{escape(route["url"], quote=True)}" '
        'target="_blank" rel="noopener noreferrer">Open T3 Code ↗</a>' if route else ""
    )
    help_action = (
        '<a class="refresh-link" href="/agents?view=t3">T3 access help</a>'
        if route_tone != "ready" else ""
    )
    observed = _checked_at("Last service check", health.observed_at) + _checked_at("Last route check", web.observed_at)
    return f'''<section aria-labelledby="t3-health-heading">
<div class="section-heading">{render_heading("T3 Code", "service-status", heading_id="t3-health-heading")}</div>
<div class="card tone-workspace">
<div class="service-detail"><strong>Service</strong><span class="card-status {service_tone}">{service_label}</span></div>
<div class="service-detail"><strong>Running version</strong><span>{escape(version or "Unavailable")}</span></div>
<div class="service-detail"><strong>HTTPS route</strong><span class="card-status {route_tone}">{route_label}</span>{route_origin}{host_only}</div>
<div class="service-detail card-description">{observed}</div>
<div class="service-detail">{open_action}<a class="refresh-link" href="/logs?service={_UNIT}">T3 service diagnostics</a>{help_action}</div>
</div></section>'''


def render_workspace(state: Any) -> str:
    """Keep coding, schedules and updates in the native T3 interface."""

    if not state.features().t3:
        return ""
    url = workspace_url(state)
    action = (f'<a class="refresh-link agent-primary" href="{escape(url, quote=True)}" '
              'target="_blank" rel="noopener noreferrer">Open T3 Code ↗</a>' if url else
              '<p class="empty">The T3 HTTPS address is unavailable. Check the gateway routes on the host '
              'or open your existing T3 Connect connection.</p>')
    return ('<section class="agent-panel t3-workspace" aria-labelledby="t3-workspace-heading">'
            '<h2 id="t3-workspace-heading">Coding workspace</h2>'
            '<p>Use T3 Code for coding conversations, provider selection, goals, worktrees, '
            'schedules, pull requests and browser preview.</p>' + action +
            '<p class="agent-help">Manage T3 updates in its environment settings. '
            'Sign in or pair through T3 when requested.</p>'
            '<p class="agent-help">Independent tasks retain Basaltwater’s run limits, '
            'host operations and execution receipts. Existing tasks and history stay here.</p></section>')

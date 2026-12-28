"""Dashboard, service status, certificate and event views."""

from __future__ import annotations

import html
import re
import urllib.parse
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any

from lib.notification_trust import CA_SUFFIX
from common.service_tools import web_panel_status as status_model
from common.service_tools import web_panel_refresh as refresh_ui
from common.service_tools.web_panel_diagnostics import SOURCES, load_errors_link
from common.service_tools.web_panel_notification_details import render_security_findings
from common.service_tools.web_panel_address import VISITED_HOST, on_host
from common.service_tools.web_panel_ca_ui import PRESET_BUTTONS, STYLE as CA_STYLE
from common.service_tools.web_panel_ca_install import (
    PUBLIC_TRUST_PATH, _certificate_scripts, certificate_ip_url, ssh_target_host,
)
from common.service_tools.web_panel_host import FILESYSTEM_STYLE, render_filesystems
from common.service_tools.web_panel_proxmox import STYLE as PROXMOX_STYLE, render_proxmox
from common.service_tools.web_panel_proxmox_views import ProxmoxQuery
from common.service_tools.web_panel_agents import render_agent_activity
from common.service_tools import web_panel_t3 as t3_panel
from common.service_tools.web_panel_templates import (
    BRAND_NETWORK,
    INSPECTION_STYLE,
    inspection_header,
    render_document,
    render_heading,
    render_icon,
)
from common.service_tools.web_panel_agent_tools import tool_link
from common.web_panel_events import (
    NOTIFICATION_ACK_ACTION,
    WEB_PANEL_NOTIFICATION_ENDPOINT,
    unresolved_notification_alerts,
)
from common.service_tools.web_panel_styles import PAGE_STYLE
from common.service_tools.web_panel_host import _format_bytes, _format_uptime, _homebox_probe_port

if TYPE_CHECKING:
    from common.service_tools.web_panel_service import WebPanelState


_ROUTE_ACCESS_STYLE = """
.route-access { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
.route-access a { display: inline-flex; align-items: center; min-height: 44px; max-width: 100%; font-size: .8rem; overflow-wrap: anywhere; }
.route-access button { min-height: 44px; }
.route-access button[hidden] { display: none; }
"""


def _system_type_label(value: str) -> str:
    if value == "server_proxmox":
        return "Proxmox"
    words = value.replace("_", " ").replace("-", " ").split()
    return " ".join("VM" if word.lower() == "vm" else word.capitalize() for word in words)


def _render_certificate_trust(
    trust: dict[str, str | bool],
    *,
    fallback_ip: object = None,
    ssh_host: object = None,
    ssh_username: str | None = None,
    proxmox: bool = False,
    public: bool = False,
    share_url: str | None = None,
    public_url: str | None = None,
) -> str:
    """Render enrollment help; public pages omit the account and host diagnostics."""
    host_command = str(trust.get("host_command", "basaltwater-web ca"))
    escaped_host_command = html.escape(host_command)
    if trust.get("publicly_trusted") is True:
        return f'''<section aria-labelledby="trust-heading">
<div class="section-heading"><div>
{render_heading("Certificate trust", "certificate", heading_id="trust-heading")}</div></div>
<div class="trust-panel-public"><strong>No certificate installation required</strong>
<p>The web certificate is issued by a publicly trusted authority.</p></div></section>'''
    if trust.get("status") == "unknown" and public:
        return f'''<section aria-labelledby="trust-heading">
<div class="section-heading"><div>
{render_heading("Certificate trust", "certificate", heading_id="trust-heading")}</div></div>
<div class="trust-panel-public status failed"><strong>Certificate trust could not be verified</strong>
<p>Installation instructions are unavailable until the machine's certificate checks pass. Sign in to the web panel for details, or ask its administrator to check <code>{escaped_host_command}</code> on the host.</p></div></section>'''
    if trust.get("status") == "unknown":
        reason = trust.get("reason")
        reason_html = (
            f'<p><strong>Gateway diagnostic:</strong> {html.escape(reason)}</p>'
            if isinstance(reason, str) and reason else ""
        )
        recovery = ""
        if reason == "configured CA certificate is missing" and host_command == "basaltwater-web ca":
            recovery = '''<p>The gateway's public CA file is missing or inaccessible. This is a VM configuration problem; installing a certificate on this device will not repair it.</p>
<details class="event-disclosure"><summary><span class="disclosure-title">Repair an older VM</span></summary><div class="event-disclosure-body">
<p>Shared gateway setup in older versions could omit the public CA copy. On a Debian VM with a saved setup, review and run a refresh over SSH or the VM console:</p>
<pre><code>sudo /opt/basaltwater/basaltwater.py refresh --dry-run
sudo /opt/basaltwater/basaltwater.py refresh
basaltwater-web ca --json</code></pre>
<p>Refresh updates Basaltwater and repeats the saved setup, including package and service updates. Gateway setup republishes the existing public CA without replacing its private key. If the diagnostic persists, check the configured CA path and permissions on the VM.</p></div></details>'''
        return f'''<section aria-labelledby="trust-heading">
<div class="section-heading"><div>
{render_heading("Certificate trust", "certificate", heading_id="trust-heading")}</div></div>
<div class="trust-panel-public status failed"><strong>Certificate trust could not be verified</strong>
{reason_html}{recovery}
<p>Check the certificate and CA on the host with <code>{escaped_host_command}</code> and rerun setup if they need repair. Once verification succeeds, reload this page for certificate download and installation instructions.</p></div></section>'''

    download_url = str(trust["url"])
    trust_url = html.escape(download_url, quote=True)
    ip_url = certificate_ip_url(download_url, fallback_ip)
    ip_download = (
        f'<a class="trust-download" href="{html.escape(ip_url)}">Download via server IP</a>' if ip_url else ""
    )
    fingerprint = str(trust["sha256"])
    ssh_target = ssh_target_host(ssh_host)
    scripts = _certificate_scripts(
        fingerprint, download_url, fallback_ip=fallback_ip, ssh_host=ssh_target,
        ssh_username=None if public else ssh_username, proxmox=proxmox,
    )
    escaped_fingerprint = html.escape(fingerprint)
    if ssh_target:
        heading = "Install with one command"
        intro = ("The SSH command fetches an installer with the certificate embedded and runs it on your device. "
                 "Check that it names the machine you set up. Without SSH access, choose HTTP for first enrollment; "
                 "that script downloads the public certificate and checks SHA-256 before installing. To copy the "
                 "file yourself, it is <code>/srv/basaltwater/web/basaltwater-ca.crt</code> on this machine.")
        verification = (f"Over SSH, your SSH login authenticates the machine. For other sources, confirm the fingerprint "
                        f"with <code>{escaped_host_command}</code> over SSH or the host console.")
    else:
        heading = "Download, verify, and install with a script"
        intro = ("For first enrollment, the script downloads the public certificate over HTTP and checks SHA-256 "
                 "before installing. If the download fails, copy <code>/srv/basaltwater/web/basaltwater-ca.crt</code> "
                 "through SSH and choose Local certificate file.")
        verification = (f"Confirm the independently obtained fingerprint with <code>{escaped_host_command}</code> "
                        f"over SSH or the host console.")
    # Visitors reach the public page by name; it must not need a click to open.
    disclosure = '<details class="trust-disclosure" open>' if public else '<details class="trust-disclosure">'
    remote = (f'<p class="trust-panel-public">With Tailscale, open <a href="{html.escape(public_url, quote=True)}">'
              f'{html.escape(public_url)}</a> instead. That address needs no certificate installation.</p>' if public_url else "")
    share = (f'<p class="trust-intro">Other devices can open these instructions without signing in at '
             f'<a href="{html.escape(share_url, quote=True)}">{html.escape(share_url)}</a>.</p>' if share_url else "")
    return f'''<section aria-labelledby="trust-heading">
<div class="section-heading"><div>
{render_heading("Certificate trust", "certificate", heading_id="trust-heading")}</div>{PRESET_BUTTONS}</div>
{remote}{disclosure}<summary><span><span class="trust-summary-label">Certificate trust</span>
<span class="trust-summary-note">One-time setup for browsers and other devices</span></span></summary>
<div class="trust-panel"><strong>Trust this machine on your device</strong>
<p>Choose the operating system on the computer where you will run the command. Install the public CA once for the panel, hosted sites, and managed HTTPS services.</p>
<p>{verification} A fingerprint or script from a page opened past a certificate warning is not proof of authenticity.</p>
<code class="fingerprint">SHA-256 {escaped_fingerprint}</code>
<h3>{heading}</h3>
<p class="trust-intro">{intro}</p>
{scripts}
<p class="trust-next"><strong>After installation:</strong> fully quit and reopen your browser or desktop client, then retry the server URL. If only one application still fails, check its separate certificate store.</p>
<div class="trust-actions"><a class="trust-download" href="{trust_url}">Download VM CA certificate</a>{ip_download}</div>
{share}
<details class="event-disclosure"><summary><span class="disclosure-title">Manual / GUI installation</span></summary><div class="event-disclosure-body">
<ol class="trust-gui">
<li>Get <code>basaltwater-ca.crt</code> using the HTTPS link on a device that already trusts the server, or copy it over SSH.</li>
<li>Compare the file's SHA-256 with the fingerprint obtained over SSH or at the host console. For a phone or tablet, transfer the verified file from a trusted computer.</li>
<li>Install the verified file using the instructions for your device.</li>
</ol>
<ul class="trust-gui">
<li><strong>Windows.</strong> Open the file and choose <strong>Install Certificate → Current User</strong>. Choose <strong>Place all certificates in the following store</strong> and select <strong>Trusted Root Certification Authorities</strong>.</li>
<li><strong>macOS.</strong> Import the file into the <strong>System</strong> keychain in Keychain Access. Open the imported certificate, expand <strong>Trust</strong>, and set <strong>Secure Sockets Layer (SSL)</strong> to <strong>Always Trust</strong>.</li>
<li><strong>Linux.</strong> Select your distribution and <strong>Local certificate file</strong> above. Select Chrome / Chromium for the browser's NSS store or Firefox for its import steps.</li>
<li><strong>Firefox on Linux.</strong> Open <strong>Settings → Privacy &amp; Security → Certificates → View Certificates → Authorities → Import</strong>, select the verified file, and enable website trust.</li>
<li><strong>ChromeOS.</strong> Open <code>chrome://certificate-manager</code>, choose <strong>Authorities → Import</strong>, and enable website trust.</li>
<li><strong>Android.</strong> Open <strong>Security &amp; privacy → More security settings → Encryption &amp; credentials → Install a certificate → CA certificate</strong> and select the verified file.</li>
<li><strong>iPhone / iPad.</strong> Open the transferred certificate and install it under <strong>Profile Downloaded</strong> in Settings. Then enable full trust under <strong>General → About → Certificate Trust Settings</strong>.</li>
</ul></div></details>
<p class="trust-intro">Transfer only the public certificate. Keep the CA private key on the VM.</p>
</div></details></section>'''


def _visited_trust(trust: dict[str, Any], visited: str | None, manifest: dict[str, Any]) -> dict[str, Any]:
    """Describe the certificate that this visitor's address uses.

    The MagicDNS name can have a public certificate while LAN addresses keep the machine's own.
    """
    if visited and visited == manifest.get("public_name"):
        return {"publicly_trusted": True}
    return {**trust, "url": on_host(str(trust["url"]), visited, manifest)} if trust.get("url") else trust


def _trust_options(manifest: dict[str, Any]) -> dict[str, Any]:
    public_name = manifest.get("public_name")
    return {
        "public_url": (on_host(str(manifest["panel_url"]), public_name, manifest)
                       if public_name and manifest.get("panel_url") else None),
        "fallback_ip": manifest.get("ca_fallback_ip", manifest.get("host")),
        "ssh_host": manifest.get("ssh_host", manifest["host"]),
        "proxmox": manifest["system_type"] == "server_proxmox",
    }


# Nginx serves this page without sign-in, including as the body of every 401.
# It names only the host and public CA details, never the account or features.
PUBLIC_TRUST_NAVIGATION = ((PUBLIC_TRUST_PATH, "Certificate trust", "trust"), ("/", "Sign in", None))


def render_public_trust(state: WebPanelState, visited_host: str | None = None) -> str:
    """Render certificate enrollment for visitors who have not signed in.

    A device away from the LAN may reach only the address it opened, so downloads
    use that address when it is one of this machine's own names.
    """
    manifest = state.manifest
    trust = state.certificate_trust()
    if trust:
        trust = _visited_trust(trust, visited_host, manifest)
        section = _render_certificate_trust(trust, **_trust_options(manifest), public=True)
    else:
        section = f'''<section aria-labelledby="trust-heading">
<div class="section-heading"><div>
{render_heading("Certificate trust", "certificate", heading_id="trust-heading")}</div></div>
<div class="trust-panel-public"><strong>No enrollment details published</strong>
<p>This machine does not publish a certificate for client installation. Ask its administrator how to trust its HTTPS certificate.</p></div></section>'''
    host = html.escape(manifest["host"])
    title, introduction = (
        ("Sign in to continue", "Browsers and apps already trust this address. This page is public; the panel itself requires sign-in.")
        if trust and trust.get("publicly_trusted") is True else
        ("Trust this machine", "Install this machine's certificate once so browsers and tools trust the web panel and its sites "
         "without warnings. This page is public; the panel itself requires sign-in."))
    header = f'''<header class="dashboard-header"><div><p class="eyebrow">Basaltwater web panel</p><h1>{title}</h1>
<p>{introduction}</p>
<dl class="meta"><div><dt>Host</dt><dd><code>{host}</code></dd></div></dl></div>
<a class="refresh-link" href="/">Sign in</a></header>'''
    return render_document(
        title="Certificate trust",
        style=PAGE_STYLE + CA_STYLE,
        header=header,
        content=section,
        navigation=PUBLIC_TRUST_NAVIGATION,
        footer='<footer><span>Certificate enrollment · no sign-in required</span><a href="/">Sign in to the web panel</a></footer>',
    )


def _render_event_history(
    rows: list[str], *, limit: int | None = 5, item_label: str = "events",
) -> str:
    if limit is None or len(rows) <= limit:
        return f'<ol class="event-list">{"".join(rows)}</ol>'
    content = f'<ol class="event-list">{"".join(rows[:limit])}</ol>'
    remaining = len(rows) - limit
    label = item_label[:-1] if remaining == 1 and item_label.endswith("s") else item_label
    content += (
        '<details class="disclosure-more">'
        f'<summary><span>Show {remaining} more {label}</span></summary>'
        f'<ol class="event-list" start="{limit + 1}">{"".join(rows[limit:])}</ol></details>'
    )
    return content


_SERVICE_STYLE = """
.service-records {display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,20rem),1fr));gap:14px;margin:0}
.service-records .metric {border-color:var(--divider);box-shadow:none;padding:14px 16px 6px;min-width:0}
.service-records dt {color:var(--text);font-weight:700;font-size:1rem}
.service-records .metric-value {font-size:.9rem;letter-spacing:0}
.service-filter,.service-clear {display:none}
@supports selector(:has(*)) {
  .service-filter {display:flex;gap:8px;align-items:center;min-height:44px;cursor:pointer;margin-right:auto}
  .service-filter input {width:1.1rem;height:1.1rem;margin:0;accent-color:var(--accent)}
  .panel-live:has([data-service-filter]:checked) .metric:has(.metric-value.active):not(:focus-within) {display:none}
  .panel-live:has([data-service-filter]:checked) .service-records:not(:has(.metric-value:not(.active),:focus-within)) + .service-clear {
    display:block;
  }
}
.service-records .metric-description {font-size:.875rem;margin:2px 0 10px}
.service-records .inspection-actions {border-top:1px solid var(--divider)}
.service-records .metric:has(.failed,.unavailable) {border-left:4px solid var(--bad)}
.service-records .metric:has(.metric-value:not(.active,.failed,.unavailable)) {border-left:4px solid var(--warning)}
.service-change {margin-bottom:12px}
.service-records .metric-value.active ~ .inspection-actions .load-errors:not(:focus) {display:none}
.service-records .metric:target {outline:2px solid var(--workspace);outline-offset:3px}
"""


def _service_summary(health: list[dict[str, str]]) -> str:
    failed = sum(row["value"] == "failed" for row in health)
    unavailable = sum(row["value"] == "Unavailable" for row in health)
    other = sum(row["value"] not in {"active", "failed", "Unavailable"} for row in health)
    parts = [f'{len(health)} {"record" if len(health) == 1 else "records"}']
    if failed:
        parts.append(f"{failed} failed")
    if unavailable:
        parts.append(f"{unavailable} unavailable")
    if other:
        parts.append(f"{other} inactive or changing state")
    if health and len(parts) == 1:
        parts.append("All active")
    return " · ".join(parts)


def render_service_status(state: WebPanelState, load: bool) -> str:
    """Render service state separately so the dashboard remains fast to open."""

    host = state.manifest["host"]
    features = state.features()
    prompts = features.prompts
    content = (
        f'<div class="empty-art">{BRAND_NETWORK}<p>Load status to see process states and open logs for individual services.</p></div>'
    )
    if load:
        reading = state.service_health()
        health = sorted(reading.value or [], key=lambda row: (
            row["value"] == "active", row["value"] != "failed", row["label"].casefold(),
        ))
        cards = "".join(
            '<div class="metric" data-panel-metric="{}"{}><dt>{}</dt><dd><span class="metric-value {}">{}</span>'
            '<span class="metric-description">{}</span>{}</dd></div>'.format(
                html.escape(record["label"]),
                f' id="service-{html.escape(record["unit"])}" tabindex="-1"' if record.get("unit") else "",
                html.escape(record["label"]),
                {"active": "active", "failed": "failed", "Unavailable": "unavailable"}.get(record["value"], ""),
                html.escape(record["value"]),
                html.escape(record["description"]),
                '<span class="inspection-actions"><a href="/logs?service={}">Inspect service</a>'.format(
                    urllib.parse.quote(record["unit"], safe=""),
                ) + load_errors_link(record["unit"]) + (tool_link("logs", "Prepare agent review", service=record["unit"]) if prompts else "") + '</span>'
                if record.get("unit") else "",
            )
            for record in health
        )
        summary = _service_summary(health) if reading.value is not None else "Status unavailable"
        filter_control = ""
        filter_empty = ""
        if len(health) > 1:
            filter_control = '<label class="service-filter"><input type="checkbox" data-service-filter>Hide active services</label>'
            filter_empty = '<p class="empty service-clear">No services to show. Clear “Hide active services” to see all records.</p>'
        content = (f'<div class="inspection-bar"><p data-service-summary>{summary}</p>{filter_control}'
                   f'{tool_link("checkup", "Prepare a system checkup") if prompts else ""}</div>'
                   '<div class="audit-issues service-change" data-service-change role="status" hidden>'
                   'The list of services changed. <a href="/services?load=1">Reload the service list</a> to update the cards and links.</div>')
        empty = ("Service status could not be loaded. Try refreshing the list." if reading.value is None else
                 "No supported local services were found.")
        content += (
            f'<dl class="service-records">{cards}</dl>{filter_empty}' if cards else
            f'<p class="empty" data-service-empty>{empty}</p>'
        )
        content = refresh_ui.region("services", "Local service status", content, status_model.service_snapshot(reading))
    header = inspection_header("Local service status", "Process state for supported services", host, "/services",
                               "Reload service list" if load else "Load local service status")
    scope = "System services and this account’s T3 Code service" if features.t3 else "System services"
    body = f'''<p class="inspection-note">{scope} · Cached for up to 30 seconds. An active process doesn’t confirm public access or application readiness.</p>
{content}{tool_link("checkup", "Prepare a system checkup") if prompts and not load else ""}'''
    footer = '<footer><a href="/">Back to dashboard</a><span>Live updates cover process status only</span></footer>' if load else '<footer><a href="/">Back to dashboard</a><span>Loaded on request · no automatic refresh</span></footer>'
    return render_document(
        client="live" if load else "static",
        title=f"Local service status · {host}",
        style=PAGE_STYLE + INSPECTION_STYLE + _SERVICE_STYLE,
        header=header,
        content=body,
        navigation=state.navigation("services"),
        footer=footer,
    )


def _render_audit_section(reading: status_model.Reading, summary: dict[str, Any], filters: dict[str, str]) -> str:
    snapshot = reading.value or {}
    events = snapshot.get("events", [])
    status = str(snapshot.get("status", "unavailable"))
    generated_at = str(snapshot.get("generated_at") or "")
    issues = snapshot.get("issues", [])
    suppressed_setup_events = snapshot.get("suppressed_setup_events", 0)
    suppressed_maintenance_events = snapshot.get("suppressed_maintenance_events", 0)
    suppressed_routine_module_events = snapshot.get("suppressed_routine_module_events", 0)
    issue_html = ""
    if isinstance(issues, list) and issues:
        issue_rows = "".join(
            f"<li>{html.escape(str(issue))}</li>" for issue in issues
        )
        issue_html = (
            '<aside class="audit-issues" role="status">'
            "<strong>Audit coverage needs attention</strong>"
            f"<ul>{issue_rows}</ul></aside>"
        )
    def _positive_count(value: object) -> int:
        return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0

    setup_count = _positive_count(suppressed_setup_events)
    maintenance_count = _positive_count(suppressed_maintenance_events)
    module_count = _positive_count(suppressed_routine_module_events)
    suppression_html = ""
    if setup_count and not maintenance_count and not module_count:
        event_label = "event" if setup_count == 1 else "events"
        suppression_html = (
            '<p class="endpoint">'
            f"Omitted {setup_count:,} routine audit {event_label} "
            "recorded during a managed Basaltwater setup.</p>"
        )
    elif setup_count or maintenance_count or module_count:
        total_suppressed = setup_count + maintenance_count + module_count
        event_label = "event" if total_suppressed == 1 else "events"
        breakdown: list[str] = []
        if setup_count:
            breakdown.append(f"{setup_count:,} during managed setup")
        if maintenance_count:
            breakdown.append(f"{maintenance_count:,} during managed package maintenance")
        if module_count:
            module_label = "kernel module autoload" if module_count == 1 else "kernel module autoloads"
            breakdown.append(f"{module_count:,} routine {module_label}")
        suppression_html = (
            '<p class="endpoint">'
            f"Omitted {total_suppressed:,} routine audit {event_label} "
            f"({', '.join(breakdown)}).</p>"
        )
    heading = render_heading("System audit log", "security", heading_id="audit-heading")
    if status == "not_applicable":
        return (f'<section aria-labelledby="audit-heading">{heading}'
                '<p class="endpoint">Not applicable on this machine. Basaltwater configures kernel auditing '
                'on standard Debian VMs and hardware.</p></section>')
    if events:
        rows = []
        for event in events:
            fact_rows: list[str] = []
            for label, name in (
                ("Modules", "module_names"),
                ("Paths", "paths"),
                ("Operations", "operations"),
                ("Results", "outcomes"),
                ("Actors", "actors"),
                ("Executables", "executables"),
                ("Audit login identity", "login_context"),
            ):
                entries = event.get(name)
                if isinstance(entries, list) and entries:
                    fact_rows.append(
                        f"<dt>{label}</dt><dd>{html.escape(', '.join(str(item) for item in entries))}</dd>"
                    )
            value_html = (
                f'<dl class="event-facts audit-facts">{"".join(fact_rows)}</dl>'
                if fact_rows
                else ""
            )
            severity = str(event.get("severity", "info"))
            severity_class = f" severity-{severity}" if severity in {"warning", "error"} else ""
            rows.append(
                '<li class="event{}"><div class="event-head"><strong>{}</strong>'
                '<span class="badge {}">{}</span></div>'
                '<p class="event-meta">{} · audit key <code>{}</code></p>{}</li>'.format(
                    severity_class,
                    html.escape(str(event.get("meaning", "Audit event"))),
                    html.escape(severity, quote=True),
                    html.escape(severity),
                    refresh_ui.render_log_time(str(event.get("timestamp", "Unknown time"))),
                    html.escape(str(event.get("key", "unknown"))),
                    value_html,
                )
            )
        content = _render_event_history(rows)
    elif status == "unavailable":
        content = "" if issues else '<p class="empty">Check the snapshot exporter and audit service.</p>'
    elif status == "degraded":
        content = '<p class="empty">The partial export returned no matching events.</p>'
    else:
        content = '<p class="empty">No matching audit events were recorded in the last 24 hours.</p>'
    history = "History from " + refresh_ui.render_log_time(generated_at, compact=True) if generated_at else "Last 24 hours"
    if status == "degraded":
        history += " · Collection incomplete"
    elif status == "unavailable":
        history = ""
    history_label = f'<span class="count">{history}</span>' if history else ""
    actions = refresh_ui.reload_section("audit-heading", "Reload event history", filters)
    if status in {"unavailable", "degraded"} or issues:
        actions += ('<a href="/logs?service=basaltwater-web-panel-audit.service">Inspect exporter</a>'
                    '<a href="/logs?service=auditd.service">Inspect audit service</a>')
    tools = (f'<nav class="catalog-nav" aria-label="Audit history">{actions}</nav>'
             '<p class="filesystem-note" data-audit-change hidden>Audit status changed. Reload the history to update the details below.</p>')
    live = refresh_ui.summary_region("audit", "Audit snapshot", tools, summary, "")
    return f'''<section aria-labelledby="audit-heading"><div class="section-heading"><div>{heading}</div>
{history_label}</div>{live}
{issue_html}{suppression_html}{content}</section>'''


def _render_notification_row(
    record: dict[str, Any],
    *,
    count: int | None = None,
    first_received: str = "",
    ack_episode: str = "",
    ack_receipt: str = "",
    csrf: str = "",
) -> str:
    notification = record["notification"]
    event = notification["event"]
    operator = notification["operator"]
    raw_severity = str(event["status"])
    severity = html.escape(raw_severity)
    severity_class = f" severity-{raw_severity}" if raw_severity in {"warning", "error"} else ""
    sender = html.escape(operator["system"])
    source = html.escape(record["source_ip"])
    received = refresh_ui.render_log_time(record["received_at"])
    timing = []
    data = notification.get("data")
    delivery = data.get("sender_delivery") if isinstance(data, dict) else None
    if isinstance(delivery, dict) and type(delivery.get("previous_failures")) is int and delivery["previous_failures"] > 0:
        timing.append(f"<span>Earlier delivery failures reported: {delivery['previous_failures']} "
                      f"({html.escape(str(delivery.get('last_failure', 'unknown')))})</span>")
    if occurred_at := event.get("occurred_at"):
        timing.append(f"<span>Reported occurrence {refresh_ui.render_log_time(occurred_at)}</span>")
    if count is None:
        meta = f"{html.escape(operator['job'])} · {html.escape(event['state'])} · reported system {sender} · from {source}"
        timing.append(f"<span>Received {received}</span>")
    elif count == 1:
        meta = f"Reported system {sender} · from {source} · 1 report"
        timing.append(f"<span>Received {received}</span>")
    else:
        meta = f"Reported system {sender} · from {source} · {count} reports"
        timing.append(f"<span>First received {refresh_ui.render_log_time(first_received)}</span>")
        timing.append(f"<span>Latest received {received}</span>")
    action_html = ""
    if actions := operator.get("suggested_actions"):
        items = "".join(f"<li>{html.escape(action)}</li>" for action in actions)
        action_html = f'<ul class="event-actions" aria-label="Suggested actions">{items}</ul>'
    summary, findings = render_security_findings(notification)
    drawers: list[str] = []
    if findings:
        drawers.append(findings)
    if details := operator.get("details"):
        label = "Sender's full report" if findings else "Report details"
        raw_class = " event-disclosure-raw" if findings else ""
        drawers.append(
            f'<details class="event-disclosure{raw_class}"><summary>'
            f'<span class="disclosure-title">{label}</span>'
            f'<span class="disclosure-meta">Raw text</span></summary>'
            f'<div class="event-disclosure-body"><pre>{html.escape(details)}</pre></div></details>'
        )
    detail_html = f'<div class="event-drawers">{"".join(drawers)}</div>' if drawers else ""
    ack_html = ""
    if ack_episode and ack_receipt and csrf:
        ack_html = (
            f'<form class="event-ack-form" method="post" action="{NOTIFICATION_ACK_ACTION}">'
            f'<input type="hidden" name="csrf" value="{html.escape(csrf, quote=True)}">'
            '<input type="hidden" name="scope" value="single">'
            f'<input type="hidden" name="episode" value="{html.escape(ack_episode, quote=True)}">'
            f'<input type="hidden" name="receipt" value="{html.escape(ack_receipt, quote=True)}">'
            '<button type="submit" class="event-ack-button">Mark reviewed</button></form>'
        )
    message = operator["what_happened"]
    if summary and message.startswith("Security monitor found activity or source coverage"):
        message = summary
    return (
        f'<li class="event{severity_class}"><div class="event-head">'
        f'<strong>{html.escape(operator["subject"])}</strong>'
        f'<div class="event-head-controls"><span class="badge {severity}">{severity}</span>{ack_html}</div></div>'
        f'<p class="event-meta">{meta}</p>'
        f'<p class="event-meta event-timing">{"".join(timing)}</p>'
        f'<p class="event-detail">{html.escape(message)}</p>{action_html}{detail_html}</li>'
    )


def _render_sender_health(events: list[dict[str, Any]]) -> str:
    """Show per-machine receipt and sender-reported delivery evidence."""
    latest_by_sender: dict[tuple[str, str] | tuple[str, int], dict[str, Any]] = {}
    for index, record in enumerate(events):
        notification = record.get("notification", {})
        operator = notification.get("operator", {})
        system = operator.get("system")
        source = record.get("source_ip")
        if not isinstance(system, str) or not system.strip():
            continue
        identity: tuple[str, str] | tuple[str, int]
        if isinstance(source, str) and source and source != "unknown":
            identity = (source, system)
        else:
            identity = (system, index)
        latest_by_sender.setdefault(identity, record)

    if not latest_by_sender:
        return ""
    now = datetime.now(timezone.utc)
    rows = []
    for record in latest_by_sender.values():
        notification = record["notification"]
        operator = notification["operator"]
        event = notification["event"]
        received = str(record.get("received_at", "Unknown time"))
        age: timedelta | None = None
        try:
            received_time = datetime.fromisoformat(received)
            if received_time.tzinfo is not None and received_time.utcoffset() is not None:
                age = now - received_time.astimezone(timezone.utc)
        except (ValueError, OverflowError):
            pass
        stale = age is not None and age >= timedelta(days=14)
        data = notification.get("data", {})
        delivery = data.get("sender_delivery") if isinstance(data, dict) else None
        failures = delivery.get("previous_failures") if isinstance(delivery, dict) else None
        has_failures = isinstance(failures, int) and not isinstance(failures, bool) and failures > 0
        if has_failures:
            state = f"{failures} earlier delivery failure{'s' if failures != 1 else ''} reported"
            if stale:
                state += " · stale"
            tone = "warning"
        elif stale:
            state, tone = "No recent contact", "warning"
        else:
            state, tone = "No delivery failure reported", ""
        detail = ""
        if has_failures:
            last_failure = delivery.get("last_failure_at")
            category = delivery.get("last_failure")
            facts = []
            if isinstance(last_failure, str) and last_failure:
                facts.append("last reported " + refresh_ui.render_log_time(last_failure))
            if isinstance(category, str) and category:
                facts.append("category " + html.escape(category))
            detail = " · " + " · ".join(facts) if facts else ""
        elif not stale and event.get("status") in {"warning", "error"}:
            state, tone = f"Latest event reported {event['status']}", "warning"
        machine = html.escape(operator["system"])
        source = html.escape(str(record.get("source_ip", "unknown")))
        last_contact = refresh_ui.render_log_time(received)
        rows.append(
            f'<li class="event"><div class="event-head"><strong>{machine}</strong>'
            f'<span class="badge {tone}">{html.escape(state)}</span></div>'
            f'<p class="event-meta">Last contact {last_contact} · from {source} · '
            f'{html.escape(str(operator.get("job", "unknown")))} · '
            f'latest event {html.escape(str(event.get("type", "unknown")))} '
            f'({html.escape(str(event.get("state", "unknown")))}){detail}</p></li>'
        )
    return (
        '<details class="panel-drawer sender-health"><summary>'
        f'<span class="drawer-title">Sender health and last contact ({len(rows)} machines)</span>'
        '</summary><div class="panel-drawer-body">'
        '<p class="endpoint">Based on the latest 100 receipts. '
        'The panel cannot observe attempts that never reach it. After 14 days without a receipt, '
        'a sender appears stale. Silence may be intentional.</p>'
        + _render_event_history(rows, limit=None)
        + '</div></details>'
    )


def _render_notification_section(
    state: WebPanelState, trust: dict[str, str | bool] | None = None,
) -> tuple[str, int]:
    if not state.notification_ingest_enabled():
        return "", 0
    events = state.notification_events()
    raw_acks = state.notification_acknowledgments() if hasattr(state, "notification_acknowledgments") else {}
    acks = raw_acks if isinstance(raw_acks, dict) else {}
    raw_csrf = getattr(state, "csrf_token", "")
    csrf = raw_csrf if isinstance(raw_csrf, str) else ""
    alerts = unresolved_notification_alerts(events, acknowledgments=acks)
    alert_rows = [
        _render_notification_row(
            alert["record"],
            count=alert["count"],
            first_received=alert["first_received_at"],
            ack_episode=str(alert.get("episode_token", "")),
            ack_receipt=str(alert.get("receipt_marker", "")),
            csrf=csrf,
        )
        for alert in alerts
    ]
    bulk_ack_html = ""
    if len(alerts) > 1 and csrf:
        items = ",".join(
            f"{alert['episode_token']}:{alert['receipt_marker']}"
            for alert in alerts
        )
        bulk_ack_html = (
            '<div class="notifications-toolbar">'
            f'<form class="event-ack-form" method="post" action="{NOTIFICATION_ACK_ACTION}">'
            f'<input type="hidden" name="csrf" value="{html.escape(csrf, quote=True)}">'
            '<input type="hidden" name="scope" value="all">'
            f'<input type="hidden" name="items" value="{html.escape(items, quote=True)}">'
            f'<button type="submit" class="event-ack-button">Mark all {len(alerts)} reviewed</button></form></div>'
        )
    if not events:
        alert_content = '<p class="empty">No remote notifications have been received.</p>'
        content = ""
    else:
        alert_content = (
            bulk_ack_html + _render_event_history(alert_rows, item_label="unresolved alerts")
            if alert_rows
            else '<p class="empty">No unresolved warning or error reports in retained history.</p>'
        )
        rows = [_render_notification_row(record) for record in events]
        content = (
            '<details class="panel-drawer history"><summary>'
            f'<span class="drawer-title">Notification history ({len(events)} received)</span>'
            f'</summary><div class="panel-drawer-body">{_render_event_history(rows, limit=None)}</div></details>'
        )
    sender_health = _render_sender_health(events)
    count = len(events)
    full_link = state.notification_ingest_url()
    link_help = ""
    if full_link:
        enrollment = ""
        if trust and trust.get("publicly_trusted") is False:
            digest = trust.get("sha256")
            if isinstance(digest, str) and re.fullmatch("[0-9a-f]{64}", digest):
                full_link += CA_SUFFIX + digest
                enrollment = (
                    "<p>Confirm the CA SHA-256 below over SSH or at the host console. "
                    "The sender downloads the public CA on port 8442 once and checks that hash "
                    "before sending notifications. Use this link only from a trusted panel session.</p>"
                )
        link_help = f'''<details class="panel-drawer notification-link"><summary><span class="drawer-title">Reveal full sender link</span></summary>
<div class="panel-drawer-body"><p>This link includes the bearer token. Reveal it only on this administrator panel and treat it as a credential.</p>
{enrollment}<pre><code>{html.escape(full_link)}</code></pre>
<p>Paste this complete URL at the hidden <code>--notify webhook -</code> prompt. Keep it out of shell history.</p></div></details>'''
    section = f'''<section aria-labelledby="notifications-heading"><div class="section-heading"><div>
{render_heading("Notifications", "notifications", heading_id="notifications-heading")}</div>
<span class="count">{len(alerts)} unresolved · {count} received</span></div>
<p class="endpoint">Latest 100 receipts at page load. Matching recovery reports or marking an alert reviewed clears it until a newer report arrives. Senders supply their own names. Use the receipt address when investigating.</p>
{alert_content}<div class="panel-drawers">{content}
{sender_health}
{link_help}
<details class="panel-drawer notification-help"><summary><span class="drawer-title">Configure a Basaltwater sender</span></summary>
<div class="panel-drawer-body"><p>Ingest endpoint <code>{WEB_PANEL_NOTIFICATION_ENDPOINT}</code></p>
<p>Choose a sender that can reach this panel on the local network or over HTTPS elsewhere. Adjust the profile, host and account for the sender, then paste the full sender link at the hidden prompt.</p>
<pre><code>basaltw setup server_lite SENDER_HOST SENDER_USER \\
  --notify webhook -</code></pre>
<p>For an existing Debian sender, use <code>basaltw patch SENDER_HOST SENDER_USER --notify webhook -</code>. Include every other notification target you want to keep. On CachyOS use <code>basaltw refresh --notify webhook -</code>.</p>
<p>Only the token becomes a bearer header. The fragment stays out of the request path. Keep the full URL private. A token-only link requires a trusted receiver certificate.</p></div></details></div>
</section>'''
    return section, len(alerts)


_FOCUS_STYLE = """
[data-panel-resource=audit] .panel-summary:empty {display:none}
[data-panel-resource=audit] .catalog-nav {margin:0}
.section-reload {display:inline-block;margin:0;max-width:100%}
.section-reload button {color:var(--accent);background:transparent;padding:0;border:0;min-height:44px;
 font-size:.85rem;font-weight:normal;text-decoration:underline;text-underline-offset:4px}
.section-reload button:hover {text-decoration-thickness:2px}
.host-focus {margin:0 0 18px;display:flex;flex-wrap:wrap;align-items:center;gap:4px 18px}
.host-focus nav {display:flex;align-items:center;flex-wrap:wrap;gap:2px 16px;font-size:.88rem}
.host-focus a {display:inline-flex;align-items:center;min-height:44px;font-weight:600}
.host-focus .attention {width:100%;padding:4px 14px;border-left:4px solid var(--warning);
 background:var(--panel);border-radius:6px}
.host-focus .attention strong {color:var(--warning)}
.host-focus .attention:has(a:not([hidden])) {display:flex}
.host-focus .attention:not(:has(a:not([hidden]))),.host-focus a[hidden] {display:none}
.host-focus + #dashboard-sections {margin-bottom:12px}
.host-focus ~ section [data-panel-resource]:not([data-panel-resource=host]) [data-panel-pause] {display:none}
.host-focus ~ section [data-panel-resource=host] [data-panel-pause]::after {content:" in this tab"}
.service-card:has(.card-status:is(.attention,.unavailable)) {border-left:4px solid var(--warning)}
"""


def _focus(features, host, web, agents, audit, unresolved: int) -> str:
    """Only use readings already collected for this page."""
    def link(key, href, label):
        hidden = "" if label else " hidden"
        return f'<a data-focus="{key}" href="{href}"{hidden}>{html.escape(label)}</a>'

    mounts = host["data"]["mounts"]
    metrics = host["data"]["metrics"]
    if mounts and mounts["root"]:
        metrics = [row for row in metrics if row["label"] not in {"Root disk", "Root inodes"}]
    issues = [row["label"] for row in metrics if row["status"] == "warning" or row["value"] == "Reboot required"
              or (re.fullmatch(r"[0-9]{1,3}% used", row["value"]) and 80 <= int(row["value"].split("%")[0]) <= 100)]
    host_label = "Check " + ", ".join(issues) if issues else ""
    if not issues and host["freshness"] != "fresh":
        host_label = "Check host readings"
    notices = link("host", "#overview-heading", host_label)
    if mounts:
        count = mounts["attention"]
        label = "Check mounted storage" if mounts["limited"] else ""
        if count:
            label = f'{count} {"filesystem" if count == 1 else "filesystems"} at 80% or more'
            if mounts["critical"]:
                label += f' · {mounts["critical"]} critical'
        notices += link("mounts", "#filesystems-heading", label)
    if web:
        counts = web["data"]["counts"]
        count = counts["attention"] + counts["unavailable"]
        label = f"Check {count} web service" + ("s" if count != 1 else "") if count else ""
        if web["freshness"] != "fresh" and not label:
            label = "Check service readings"
        notices += link("web", "#services-heading", label)
    if audit["data"]["applicable"]:
        flagged = audit["data"]["flagged"]
        label = "Check audit coverage" if audit["freshness"] != "fresh" else ""
        if flagged:
            label = f'Review {flagged} audit {"event" if flagged == 1 else "events"}'
        notices += link("audit", "#audit-heading", label)
    if unresolved:
        notices += link("notifications", "#notifications-heading",
                        f'{unresolved} unresolved {"notification" if unresolved == 1 else "notifications"}')
    actions = ""
    if features.prompts:
        data = agents["data"] if agents else {}
        problem = (not agents or agents["freshness"] != "fresh"
                   or data.get("paused") or data.get("scheduler_error") or data.get("latest") in {"failed", "blocked", "interrupted"})
        notices += link("agents", "/agents", "Review agent activity" if problem else "")
        active, queued = data.get("running", 0), data.get("queued", 0)
        actions += link("work", "/agents?view=tasks", f"{active} running · {queued} queued" if active or queued else "")
        actions += '<a href="/agents?view=new">New task</a>'
    actions += '<a href="/storage">Inspect storage</a><a href="/services?load=1">Check local services</a>'
    actions += '<a id="maintenance-heading" href="/jobs">View scheduled jobs</a>'
    if features.admin_page:
        actions += '<a href="/admin?view=requests">Review approvals</a>'
    return ('<div class="host-focus"><nav class="attention" aria-label="Needs attention"><strong>Needs attention</strong>'
            + notices + '</nav><nav aria-label="Quick actions">' + actions + '</nav></div>')


def render_page(state: WebPanelState, *, proxmox_query: ProxmoxQuery | None = None, reload_marker: bool = False) -> str:
    """Render the dashboard with progressively enhanced certificate help."""

    manifest = state.manifest
    features = state.features()
    web_reading = state.web_services()
    t3_section = t3_panel.render_dashboard(
        state.status_cache, web_reading, pairing_available=state.credential_transport_available(),
    ) if features.t3 else ""
    services = web_reading.value or []
    service_cards = ""
    gateway_routes = False
    for record in services:
        description = record["description"] or "Open this service"
        label = record["label"]
        kind = "Web service"
        for prefix, service_kind in (
            ("HTTPS service: ", "HTTPS service"),
            ("Published site: ", "Published site"),
        ):
            if label.startswith(prefix):
                label = label.removeprefix(prefix)
                kind = service_kind
                break
        upstream = record.get("upstream")
        if record.get("published_site"):
            kind = "Published site"
        elif record.get("project"):
            kind = "Project preview"
        if description in {"live", "not responding"}:
            description = ""
        status_html = '<span class="card-status {}">{}</span>'.format(
            record["status"], html.escape(record["status_text"])
        )
        icon, category = {
            "Published site": ("web-services", "sea"),
            "HTTPS service": ("service-status", "workspace"),
            "Project preview": ("web-services", "workspace"),
        }.get(kind, ("web-services", "water"))
        if upstream or kind == "Published site":
            gateway_routes = True
            url = html.escape(record["url"], quote=True)
            hostname = urllib.parse.urlsplit(record["url"]).hostname
            host_only = record.get("access_scope") == "host" or hostname in {"localhost", "127.0.0.1", "::1"}
            url_label = "Host URL" if host_only else "LAN URL"
            project = f'<span class="card-description">Project <strong>{html.escape(record["project"])}</strong></span>' if record.get("project") else ""
            target = html.escape(upstream or "")
            if record.get("unit"):
                target += f' · {html.escape(record["unit"])}'
            unit = record.get("unit")
            diagnostics = (f'<a href="/logs?service={unit}">Inspect service</a>'
                           if unit in SOURCES and (unit != "t3code.service" or features.t3) else "")
            target_line = f'<span class="card-description">Forwards to <code>{target}</code></span>' if upstream else ""
            origin = ""
            if upstream:
                check = "HTTP health check" if _homebox_probe_port(record) is not None else "TCP connection check"
                origin = f'<span class="card-description">{check} from this host · Client device untested</span>'
            service_cards += f'''<article class="card service-card tone-{category}" data-panel-service="{record["id"]}">
<div class="card-top"><span class="action-icon">{render_icon(icon)}</span>
<span class="service-title"><strong>{html.escape(label)}</strong><span class="service-kind">{kind}</span></span></div>
{project}{target_line}<div class="service-detail">{status_html}{origin}</div>
<div class="card-url route-access" data-route-access><span>{url_label}</span> <a data-route-url href="{url}">{url}</a>
<button type="button" data-route-copy hidden>Copy URL</button> <span data-route-copy-status role="status"></span>
{diagnostics}</div></article>'''
            continue
        service_cards += (
            '<a class="card service-card tone-{}" data-panel-service="{}" href="{}"><span class="card-top"><span class="action-icon">{}</span>'
            '<span class="service-title"><strong>{}</strong><span class="service-kind">{}</span></span>'
            '<span class="service-arrow" aria-hidden="true">&#8599;</span></span>'
            '<span class="service-detail">{}{}</span><span class="card-url">{}</span></a>'
        ).format(
            category,
            record["id"],
            html.escape(record["url"], quote=True),
            render_icon(icon),
            html.escape(label),
            kind,
            status_html,
            f'<span class="card-description">{html.escape(description)}</span>' if description else "",
            html.escape(record["url"]),
        )

    access_rows = "".join(
        "<li><strong>{}</strong><code>{}</code><span>{}</span></li>".format(
            html.escape(str(record.get("label", "Access"))),
            html.escape(str(record.get("value", ""))),
            html.escape(str(record.get("description", ""))),
        )
        for record in manifest["access"]
        if isinstance(record, dict) and record.get("value")
    )
    access_content = f'<ul class="access-list">{access_rows}</ul>' if access_rows else ""

    overview_reading = state.system_overview()
    overview = overview_reading.value or []
    overview_cards = ""
    pressure_cards = ""
    host_snapshot = status_model.host_snapshot(overview_reading)
    mounts = host_snapshot["data"]["mounts"]
    for record in overview:
        if record.get("kind") in {"filesystem", "filesystem_issue"}:
            continue
        if mounts and mounts["root"] and record["label"] in {"Root disk", "Root inodes"}:
            continue
        value = record["value"]
        tone = record.get("status", "") if record.get("status") in {"warning", "unavailable"} else ""
        meter = ""
        percent = value.removesuffix("% used")
        if (
            record["label"] in {"Memory", "Root disk", "Swap", "Root inodes"} and value.endswith("% used")
            and 1 <= len(percent) <= 3 and percent.isascii() and percent.isdigit()
            and 0 <= int(percent) <= 100
        ):
            tone = "warning" if int(percent) >= 80 else ""
            meter = (
                f'<meter min="0" max="100" low="80" high="95" optimum="0" value="{int(percent)}" '
                f'aria-label="{html.escape(record["label"], quote=True)} used">{int(percent)}%</meter>'
            )
        elif value == "Reboot required":
            tone = "warning"
        elif value == "Unavailable":
            tone = "unavailable"
        card = (
            '<div class="metric" data-panel-metric="{}"><dt>{}</dt><dd><span class="metric-value {}">{}</span>{}'
            '<span class="metric-description">{}</span></dd></div>'
        ).format(
            html.escape(record["label"], quote=True), html.escape(record["label"]), tone, html.escape(value), meter,
            html.escape(record["description"]),
        )
        if record.get("kind") == "pressure":
            pressure_cards += card
        else:
            overview_cards += card
    pressure_section = (
        '<h3>Resource pressure</h3><p class="filesystem-note">Share of time when tasks waited for CPU, memory, or I/O. '
        'These kernel averages measure stalls, not utilization.</p>'
        f'<dl class="overview-grid">{pressure_cards}</dl>'
        if pressure_cards else ""
    )
    proxmox_section = (
        render_proxmox(state.status_cache.read("proxmox", 60, state.proxmox_snapshot).value or {"available": False, "issues": []},
                       manifest, _format_bytes, _format_uptime, query=proxmox_query)
        if manifest["system_type"] == "server_proxmox" else ""
    )
    if proxmox_section:
        inventory = refresh_ui.state_region(state, "proxmox", "Proxmox snapshot",
            '<p class="filesystem-note">Only this summary updates automatically. Reload to see newer inventory details.</p>' + proxmox_section,
            summary="Proxmox snapshot summary")
        proxmox_section = f'''<section aria-labelledby="proxmox-heading">
{render_heading("Proxmox overview", "dashboard", heading_id="proxmox-heading")}{inventory}</section>'''
    trust = state.certificate_trust()
    if trust:
        visited = VISITED_HOST.get()
        trust = _visited_trust(trust, visited, manifest)
        panel_url = manifest.get("panel_url")
        share_url = (on_host(panel_url, visited, manifest).rstrip("/") + PUBLIC_TRUST_PATH
                     if isinstance(panel_url, str) and urllib.parse.urlsplit(panel_url).scheme == "https" else None)
        trust_section = _render_certificate_trust(trust, **_trust_options(manifest), ssh_username=manifest["username"],
                                                  share_url=share_url)
    elif gateway_routes:
        trust_section = _render_certificate_trust({"status": "unknown"})
    else:
        trust_section = ""
    audit_reading = state.status_cache.read("audit", 300, state.audit_snapshot)
    audit = status_model.audit_summary(audit_reading)
    notification_section, unresolved = _render_notification_section(state, trust)

    title = str(manifest.get("title") or "Managed machine")
    host = html.escape(manifest["host"])
    username = html.escape(manifest["username"])
    system_type = html.escape(_system_type_label(manifest["system_type"]))
    access_count = sum(
        1
        for record in manifest["access"]
        if isinstance(record, dict) and record.get("value")
    )
    access_label = f"{access_count} method" + ("" if access_count == 1 else "s")
    refresh_url = "/"
    filters: dict[str, str] = {}
    if proxmox_query:
        defaults = ProxmoxQuery()
        filters = {"pve_" + key: value for key, value in vars(proxmox_query).items()
                   if value != getattr(defaults, key)}
        if filters:
            refresh_url += "?" + urllib.parse.urlencode(filters)
    if not reload_marker:
        filters = {"reload": "1", **filters}
    audit_section = _render_audit_section(audit_reading, audit, filters)
    stamp = host_snapshot["observed_at"]
    filesystem_section = render_filesystems(
        overview, _format_bytes, filters=filters,
        observed=refresh_ui.render_log_time(stamp, compact=True) if stamp else "Observation time unknown",
    )
    header = f'''<header class="dashboard-header"><div><p class="eyebrow">Basaltwater web panel</p><h1>{html.escape(title)}</h1>
<dl class="meta"><div><dt>Host</dt><dd><code>{host}</code></dd></div>
<div><dt>System</dt><dd>{system_type}</dd></div>
<div><dt>User</dt><dd>{username}</dd></div></dl></div>
<a class="refresh-link" href="{html.escape(refresh_url, quote=True)}">Refresh dashboard</a></header>'''
    dashboard_sections = [("overview-heading", "System overview")]
    if t3_section:
        dashboard_sections.append(("t3-health-heading", "T3 Code"))
    if proxmox_section:
        dashboard_sections.append(("proxmox-heading", "Proxmox"))
    if filesystem_section:
        dashboard_sections.append(("filesystems-heading", "Mounted storage"))
    if features.prompts:
        dashboard_sections.append(("agent-activity-heading", "Agent activity"))
    web_snapshot = status_model.web_snapshot(web_reading) if services or web_reading.value is None else None
    if web_snapshot:
        dashboard_sections.append(("services-heading", "Web services"))
    dashboard_sections.append(("audit-heading", "System audit log"))
    if notification_section:
        dashboard_sections.append(("notifications-heading", "Notifications"))
    if access_rows:
        dashboard_sections.append(("access-heading", "Access"))
    if trust_section:
        dashboard_sections.append(("trust", "Certificate trust"))
    section_nav = ('<nav class="catalog-nav" id="dashboard-sections" aria-label="Dashboard sections" tabindex="-1">'
                   '<span>On this page</span><button type="button" aria-controls="dashboard-links">On this page</button>'
                   '<div id="dashboard-links">') + "".join(
        f'<a href="#{anchor}">{label}</a>' for anchor, label in dashboard_sections
    ) + '</div></nav>'
    services_section = ""
    if web_snapshot:
        cards = '<p data-web-summary>Web service discovery is unavailable.</p>'
        if services:
            counts = web_snapshot["data"]["counts"]
            summary = f"{len(services)} service" + ("" if len(services) == 1 else "s")
            summary += f" · {counts['ready']} responding"
            attention = counts["attention"] + counts["unavailable"]
            if attention:
                summary += f" · {attention} {'needs' if attention == 1 else 'need'} attention"
            if counts["unchecked"]:
                summary += f" · {counts['unchecked']} not checked"
            cards = f'<p class="count" data-web-summary>{summary}</p><div class="grid service-grid">{service_cards}</div>'
        tools = '<a href="/logs">Inspect service logs</a>'
        if gateway_routes and not (trust and trust.get("publicly_trusted") is True):
            tools += '<a href="#trust">Certificate trust instructions</a>'
        cards += (f'<nav class="catalog-nav" aria-label="Web service tools">{tools}</nav>'
                  '<div data-web-change hidden>Service links changed. '
                  + refresh_ui.reload_section("services-heading", "Reload links", filters) + '</div>')
        services_section = f'''<section aria-labelledby="services-heading">
{render_heading("Web services", "web-services", heading_id="services-heading")}
{refresh_ui.region("web", "Web services", cards, web_snapshot)}</section>'''
    access_section = f'''<section aria-labelledby="access-heading"><div class="section-heading"><div>
{render_heading("Access", "access", heading_id="access-heading")}</div>
<span class="count">{access_label}</span></div>{access_content}</section>''' if access_rows else ""
    agents = refresh_ui.reading(state, "agents") if features.prompts else None
    body = f'''{_focus(features, host_snapshot, web_snapshot, agents, audit, unresolved)}{section_nav}<section aria-labelledby="overview-heading"><div class="section-heading"><div>
{render_heading("System overview", "dashboard", heading_id="overview-heading")}</div>
<span class="count">Host readings · cached up to 30 seconds</span></div>
{refresh_ui.region("host", "System overview", '<dl class="overview-grid host-overview">' + overview_cards + '</dl>' + pressure_section, host_snapshot)}</section>
{t3_section}{proxmox_section}{filesystem_section}
{render_agent_activity(state, summary=refresh_ui.agent_region(agents)) if features.prompts else ""}
{services_section}
{audit_section}{notification_section}
{access_section}{'<div id="trust">' + trust_section + '</div>' if trust_section else ""}
'''
    footer = f'<footer><a href="#dashboard-sections">↑ Back to sections</a><span>Authenticated as {username}</span></footer>'
    return render_document(
        client="live",
        title=f"Web panel · {title}",
        style=(PAGE_STYLE + _FOCUS_STYLE + FILESYSTEM_STYLE + CA_STYLE + (PROXMOX_STYLE if proxmox_section else "")
               + (_ROUTE_ACCESS_STYLE if gateway_routes else "")),
        header=header,
        content=body,
        navigation=state.navigation("dashboard"),
        footer=footer,
    )

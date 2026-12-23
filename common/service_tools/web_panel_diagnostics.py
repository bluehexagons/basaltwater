"""On-demand, unprivileged service diagnostics for the authenticated panel."""

from __future__ import annotations

import os
import re
import subprocess
import threading
import time
from dataclasses import dataclass, replace
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any

from lib.diagnostic_redaction import redact_diagnostic_text as _redact_log_message

if TYPE_CHECKING:
    import selectors
    from common.service_tools.web_panel_templates import NavigationItem


def __getattr__(name: str) -> Any:
    if name == "selectors":
        import selectors as module

        globals()[name] = module
        return module
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

SYSTEM_UNITS = {
    "nginx.service": "Web gateway",
    "ssh.service": "SSH",
    "gogs.service": "Gogs",
    "homebox.service": "HomeBox",
    "docker.service": "Docker",
    "smbd.service": "File sharing",
    "xrdp.service": "Remote desktop",
    "xrdp-sesman.service": "Remote desktop sessions",
    "basaltwater-guacamole.service": "Browser desktop gateway",
    "basaltwater-syncthing.service": "File synchronization",
    "antistatic.service": "Antistatic lobby",
    "antistatic-db.service": "Antistatic database",
    "fail2ban.service": "Login protection",
    "auditd.service": "System audit",
    "pveproxy.service": "Proxmox web proxy",
    "pvedaemon.service": "Proxmox API daemon",
    "pvestatd.service": "Proxmox host statistics",
    "pve-cluster.service": "Proxmox cluster filesystem",
    "pve-firewall.service": "Proxmox firewall",
    "proxmox-firewall.service": "Proxmox nftables firewall",
    "corosync.service": "Corosync cluster messaging",
    "basaltwater-web-panel.service": "Web panel",
}
JOB_SERVICES = {
    "auto-update-apt.service": "Package updates",
    "auto-update-uv.service": "uv updates",
    "auto-update-node.service": "Node.js updates",
    "auto-update-gogs.service": "Gogs updates",
    "auto-update-homebox.service": "HomeBox updates",
    "auto-update-godot.service": "Godot updates",
    "auto-update-blender.service": "Blender updates",
    "security-monitor.service": "Security monitoring",
    "auto-restart-if-needed.service": "Automatic restart check",
    "cleanup-maintenance.service": "System cleanup",
    "user-cache-maintenance.service": "User cache cleanup",
    "storage-ops.service": "Storage operations",
    "basaltwater-web-panel-audit.service": "Audit snapshot exporter",
    "basaltwater-maintenance-agent.service": "Maintenance agent",
}
SOURCES = {
    **SYSTEM_UNITS,
    **JOB_SERVICES,
    "t3code.service": "T3 Code (current user)",
}
WINDOWS = {"1h": "Last hour", "24h": "Last 24 hours", "168h": "Last 7 days", "boot": "Current boot"}
PRIORITIES = {"4": "Warnings and errors", "3": "Errors only", "7": "All priorities"}
PROPERTIES = {
    "LoadState": "Unit availability",
    "ActiveState": "Process state",
    "SubState": "Process detail",
    "UnitFileState": "Start at boot",
    "ActiveEnterTimestamp": "Last activated",
    "NRestarts": "Automatic restarts",
    "MemoryCurrent": "Current memory",
    "TasksCurrent": "Current tasks",
    "Result": "Last service result",
    "ExecMainStatus": "Main process exit status",
}
_MAX_BYTES = 64 * 1024
_TIMEOUT = 5
_COLLECTORS = threading.BoundedSemaphore(2)

STYLE = """
.diagnostic-controls {container-type:inline-size}
.diagnostic-filters {font-size:.9375rem;grid-template-columns:1.2fr 1fr 1.2fr 1.4fr auto}
#service-filter {scroll-margin-top:3.5rem}
@container (max-width:64rem) {
  .diagnostic-filters {grid-template-columns:repeat(3,minmax(0,1fr))}
  .diagnostic-filters > div:last-of-type {grid-column:span 2}
}
@container (max-width:42rem) {
  .diagnostic-filters {grid-template-columns:repeat(2,minmax(0,1fr))}
  .diagnostic-filters > div:last-of-type {grid-column:auto}
  .diagnostic-filters button {grid-column:1/-1}
}
@container (max-width:29rem) {
  .diagnostic-filters {grid-template-columns:minmax(0,1fr);padding:14px}
}
.diagnostic-controls .endpoint,.diagnostic-runtime .endpoint,.diagnostic-followup .endpoint {font-size:.875rem}
.diagnostic-controls .diagnostic-filters {margin-bottom:8px}
.diagnostic-controls .endpoint {margin:0}
.diagnostic-followup {margin-top:18px;border-top:1px solid var(--divider)}
.diagnostic-followup details {margin-top:0}
.diagnostic-followup nav {margin:0}
.diagnostic-followup p {margin:4px 0}
.diagnostic-followup .refresh-link {padding:0}
.diagnostic-followup summary {font-weight:650}
.diagnostic-runtime .overview-grid {grid-template-columns:repeat(auto-fit,minmax(min(100%,13rem),1fr));
  gap:12px 18px;padding:14px;border:1px solid var(--divider);border-radius:10px;background:var(--panel)}
@media(max-width:35rem) {
  .diagnostic-runtime .overview-grid {grid-template-columns:repeat(auto-fit,minmax(min(100%,8.5rem),1fr))}
  .journal-entry .event-head {flex-direction:row;align-items:center;flex-wrap:wrap}
}
#diagnostic-results {display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;
  gap:4px 16px;padding:10px 16px;margin:16px 0;scroll-margin-top:16px;
  border-left:3px solid var(--accent);background:var(--accent-soft);border-radius:6px}
#diagnostic-results p {margin:0;font-size:.9375rem}
#diagnostic-results .journal-scope {margin:3px 0 0;color:var(--muted);font-size:.875rem}
#diagnostic-results .catalog-nav,.journal-tools {margin:0}
.diagnostic-runtime .endpoint {margin-top:6px}
.diagnostic-runtime .metric {min-height:0;min-width:0;padding:0;border:0;border-radius:0;box-shadow:none}
.diagnostic-runtime .metric-value {font-size:1rem}
.journal-scope code {white-space:pre-wrap}
.journal-tools {margin-bottom:6px}
.journal-entry time {color:var(--muted);font-size:.875rem}
.journal-entry pre {margin:8px 0 0;font-size:.875rem}
.journal-entry {min-width:0;padding:12px 14px}
"""


@dataclass(frozen=True)
class DiagnosticQuery:
    service: str = "nginx.service"
    window: str = "1h"
    priority: str = "4"
    load: bool = False
    search: str = ""
    explicit_service: bool = False


def parse_query(raw: str) -> DiagnosticQuery:
    """Accept only fixed diagnostic choices, with no arbitrary unit or path."""

    if len(raw) > 2048:
        raise ValueError("Diagnostic query is too long")
    import urllib.parse

    values = urllib.parse.parse_qs(raw, keep_blank_values=True, max_num_fields=5)
    choices = {"service": SOURCES, "window": WINDOWS, "priority": PRIORITIES, "load": {"1": "Load"}}
    for key, entries in values.items():
        if key == "search":
            if len(entries) != 1 or len(entries[0]) > 120 or any(ord(c) < 32 for c in entries[0]):
                raise ValueError("Invalid message search")
            continue
        if key not in choices or len(entries) != 1 or entries[0] not in choices[key]:
            raise ValueError("Invalid diagnostic filter")
    return DiagnosticQuery(
        service=values.get("service", ["nginx.service"])[0],
        window=values.get("window", ["1h"])[0],
        priority=values.get("priority", ["4"])[0],
        load="load" in values,
        search=values.get("search", [""])[0],
        explicit_service="service" in values,
    )


def _command_issue(command: list[str], code: int, output: str) -> str:
    """Explain fixed collection failures without displaying raw stderr."""

    # JSON journal messages may themselves report application permissions or
    # bus failures. Only command diagnostics can establish collector failure.
    lowered = "\n".join(
        line for line in output.splitlines() if not line.lstrip().startswith("{")
    ).lower()
    if command[0] == "journalctl" and any(phrase in lowered for phrase in (
        "insufficient permissions", "permission denied", "access denied",
        "not seeing messages from other users",
    )):
        return (
            "Journal access is restricted for this process. Basaltwater setup grants managed journal "
            "permissions to the panel and task worker services; login shells keep their own groups. "
            "Check which process ran the query before repeating setup."
        )
    if "--user" in command and "failed to connect to" in lowered and "bus" in lowered:
        return "The panel account's user service manager is unavailable. Check its user session and T3 Code service over SSH."
    no_matches = (
        code == 1 and command[0] == "journalctl"
        and any(arg.startswith("--grep=") for arg in command)
        and output.strip() in {"", "-- No entries --"}
    )
    if code and not no_matches:
        source = "Journal query" if command[0] == "journalctl" else "Service status query"
        return f"{source} unavailable (exit status {code}); inspect this service over SSH."
    return ""


def _bounded_command(command: list[str], *, timeout: float | None = None,
                     max_bytes: int | None = None) -> tuple[str, str]:
    """Bound a fixed command's runtime and captured output; always reap it."""
    selectors_mod = globals().get("selectors") or __getattr__("selectors")

    output = bytearray()
    limit = _MAX_BYTES if max_bytes is None else max_bytes
    deadline = time.monotonic() + (_TIMEOUT if timeout is None else timeout)
    try:
        with subprocess.Popen(
            command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, env={**os.environ, "LC_ALL": "C", "SYSTEMD_COLORS": "0"},
        ) as process:
            try:
                with selectors_mod.DefaultSelector() as selector:
                    selector.register(process.stdout, selectors_mod.EVENT_READ)
                    while True:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0 or not selector.select(remaining):
                            return output.decode("utf-8", errors="replace"), "Query timed out; results may be incomplete."
                        chunk = os.read(process.stdout.fileno(), min(4096, limit + 1 - len(output)))
                        if not chunk:
                            code = process.wait(timeout=max(0.01, deadline - time.monotonic()))
                            decoded = output.decode("utf-8", errors="replace")
                            return decoded, _command_issue(command, code, decoded)
                        output.extend(chunk)
                        if len(output) > limit:
                            return output[:limit].decode("utf-8", errors="replace"), "Output limit reached; narrow the time window or priority."
            finally:
                if process.poll() is None:
                    process.kill()
                process.wait()
    except FileNotFoundError:
        return "", f"Query unavailable; {command[0]} is not installed or could not be found."
    except (OSError, subprocess.TimeoutExpired):
        return "", "Query unavailable; the local diagnostic command could not complete."


def _journal_command(query: DiagnosticQuery) -> list[str]:
    # System units running as non-root users can write to split user journals.
    # --system would hide those application records while retaining PID 1's
    # lifecycle messages. Keep the unit filter across all readable journals.
    scope = ["--user"] if query.service == "t3code.service" else []
    command = [
        "journalctl", *scope,
        "--unit=" + query.service, "--no-pager", "--lines=100", "--reverse",
        "--priority=" + query.priority,
    ]
    command += ["--boot=0"] if query.window == "boot" else ["--since=-" + query.window]
    if query.search:
        command += ["--grep=" + re.escape(query.search), "--case-sensitive=no"]
    return command


def collect_diagnostics(query: DiagnosticQuery) -> dict[str, object]:
    """Load bounded runtime properties and the newest 100 matching messages."""

    if (
        query.service not in SOURCES or query.window not in WINDOWS or query.priority not in PRIORITIES
        or len(query.search) > 120 or any(ord(c) < 32 for c in query.search)
    ):
        raise ValueError("Invalid diagnostic filter")
    if not _COLLECTORS.acquire(blocking=False):
        return {"issues": ["Diagnostics are busy. Try loading again shortly."], "properties": {}, "events": []}
    from datetime import datetime, timezone
    import json

    try:
        scope = ["--user"] if query.service == "t3code.service" else []
        properties, property_issue = _bounded_command([
            "systemctl", *scope, "show", query.service, "--no-pager",
            "--property=" + ",".join(PROPERTIES),
        ])
        fields = dict(line.split("=", 1) for line in properties.splitlines() if "=" in line)
        fields = {key: value for key, value in fields.items() if key in PROPERTIES}
        command = [
            *_journal_command(query), "--output=json",
            "--output-fields=MESSAGE,PRIORITY,__REALTIME_TIMESTAMP",
        ]
        journal, journal_issue = _bounded_command(command)
        issues = [issue for issue in (property_issue, journal_issue) if issue]
        if not fields and not property_issue:
            issues.append("Service properties were unavailable.")
        if fields.get("LoadState") == "not-found":
            issues.append("This service is not installed on this host. Historical journal entries may still be available.")
        events = []
        for line in journal.splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                if line.strip() and line.strip() != "-- No entries --" and not journal_issue:
                    issues.append("Journal access or output is incomplete; some entries may be hidden.")
                continue
            if not isinstance(event, dict):
                issues.append("An unreadable journal record was omitted.")
                continue
            message = event.get("MESSAGE")
            if not isinstance(message, str):
                message = "[Binary or oversized message omitted by the journal]"
            else:
                message = _redact_log_message(message)
            timestamp = "Unknown time"
            try:
                timestamp = datetime.fromtimestamp(
                    int(event.get("__REALTIME_TIMESTAMP", "")) / 1_000_000, timezone.utc,
                ).isoformat(timespec="seconds")
            except (ValueError, TypeError, OverflowError, OSError):
                pass
            priority = str(event.get("PRIORITY", ""))
            events.append({"message": message, "timestamp": timestamp, "priority": priority})
            if len(events) == 100:
                break
        if len(events) == 100:
            issues.append("Entry limit reached: only the newest 100 matches are shown. Narrow the time window or message search to inspect other entries.")
        return {"properties": fields, "events": events, "issues": list(dict.fromkeys(issues))}
    finally:
        _COLLECTORS.release()


def _options(choices: dict[str, str], selected: str) -> str:
    import html

    return "".join(
        f'<option value="{html.escape(key, quote=True)}"{" selected" if key == selected else ""}>{html.escape(label)}</option>'
        for key, label in choices.items()
    )


def _property_value(key: str, value: str) -> str:
    if not value or value in {"[not set]", "infinity", "18446744073709551615"}:
        return "Not reported"
    if key == "MemoryCurrent" and value.isdigit():
        return f"{int(value) / (1024 ** 2):.1f} MiB"
    return value


def load_errors_link(service: str) -> str:
    """Only an explicit click reads the selected service's journal."""
    if service not in SOURCES:
        return ""
    import html
    import urllib.parse

    query = urllib.parse.urlencode({"service": service, "window": "24h", "priority": "3", "load": "1"})
    return f'<a class="load-errors" href="/logs?{html.escape(query)}#diagnostic-results">Load errors · 24h</a>'


def _journal_tools(query: DiagnosticQuery) -> str:
    """Change one applied filter at a time, leaving any other constraints intact."""
    filters = {"service": query.service, "window": query.window, "priority": query.priority,
               "search": query.search, "load": "1"}
    changes = []
    if query.search:
        changes.append(("Clear message filter", "search", ""))
    if query.priority != "7":
        changes.append(("Show all priorities", "priority", "7"))
    if query.window in {"1h", "boot"}:
        changes.append(("Search last 24 hours", "window", "24h"))
    elif query.window == "24h":
        changes.append(("Search last 7 days", "window", "168h"))
    if not changes:
        return ""
    import html
    import urllib.parse

    links = []
    for label, key, value in changes:
        params = urllib.parse.urlencode({**filters, key: value})
        links.append(f'<a href="/logs?{html.escape(params)}#diagnostic-results">{label}</a>')
    return f'<nav class="catalog-nav journal-tools" aria-label="Adjust journal filters">{"".join(links)}</nav>'


def render_diagnostics(
    query: DiagnosticQuery,
    style: str,
    host: str,
    *,
    navigation: Iterable[NavigationItem] | None = None,
    agent_tools: bool = False,
    sources: dict[str, str] | None = None,
) -> str:
    """Render a separate screen; opening the form never invokes a collector."""
    import html
    import shlex

    from common.service_tools.web_panel_templates import panel_navigation, render_document, render_heading

    sources = dict(SOURCES if sources is None else sources)
    if (not query.explicit_service and not query.load and query.service == "nginx.service"
            and query.service not in sources and sources):
        query = replace(query, service=next(iter(sources)))
    historical = query.service not in sources
    if historical:
        # A saved link can still inspect historical logs after removal.
        sources[query.service] = SOURCES[query.service] + " (historical logs)"

    content = '<p class="empty">Choose a service and select Load diagnostics. No log query has run yet.</p>'
    if query.load:
        from common.service_tools.web_panel_refresh import render_log_time

        result = collect_diagnostics(query)
        historical = historical or result["properties"].get("LoadState") == "not-found"
        issues = "".join(f'<li>{html.escape(issue)}</li>' for issue in result["issues"])
        warning = f'<aside class="audit-issues" role="status"><strong>Collection notice</strong><ul>{issues}</ul></aside>' if issues else ""
        metrics = "".join(
            '<div class="metric"><dt>{}</dt><dd class="metric-value">{}</dd></div>'.format(
                html.escape(PROPERTIES[key]), html.escape(_property_value(key, value)),
            ) for key, value in result["properties"].items()
        )
        rows = []
        severity_names = {"0": "Emergency", "1": "Alert", "2": "Critical", "3": "Error", "4": "Warning", "5": "Notice", "6": "Info", "7": "Debug"}
        for event in result["events"]:
            severity = severity_names.get(event["priority"], "Unknown priority")
            badge = "error" if event["priority"] in {"0", "1", "2", "3"} else "warning" if event["priority"] == "4" else "info"
            message = event["message"]
            safe_message = _redact_log_message(message) if isinstance(message, str) else "[Invalid message omitted]"
            rows.append(
                '<li class="event journal-entry journal-{}"><div class="event-head">{}<span class="badge {}">{}</span></div><pre>{}</pre></li>'.format(
                    badge, render_log_time(event["timestamp"], compact=True), badge, severity, html.escape(safe_message),
                )
            )
        if rows:
            logs = f'<ol class="event-list">{"".join(rows)}</ol>'
        elif result["issues"]:
            logs = '<p class="empty">No matching entries are visible. Collection notices above explain the limits; this is not proof of a clean service.</p>'
        else:
            logs = '<p class="empty">No matching entries were returned for these filters. Older entries may have rotated out.</p>'
        runtime = ('<p class="endpoint">Current values depend on the service manager and its accounting settings.</p>'
                   f'<dl class="overview-grid">{metrics}</dl>' if metrics else
                   '<p class="empty">No runtime details were reported for this service.</p>')
        search = f' · Message contains <bdi><code>{html.escape(query.search)}</code></bdi>' if query.search else ""
        count = "1 entry" if len(rows) == 1 else f"{len(rows)} entries"
        content = f'''<div id="diagnostic-results" tabindex="-1">
<div><p>Results for <strong>{html.escape(sources[query.service])}</strong></p>
<div class="journal-scope">{html.escape(query.service)} · {WINDOWS[query.window]} · {PRIORITIES[query.priority]}{search}</div></div>
<nav class="catalog-nav" aria-label="Diagnostic results"><a href="#service-filter">Edit filters</a><a href="#journal-heading">Jump to entries</a><a href="#runtime-heading">Runtime</a><a href="#ssh-inspection">SSH command</a></nav></div>
{warning}<section aria-labelledby="journal-heading"><div class="section-heading">{render_heading("Recent journal entries", "diagnostics", heading_id="journal-heading")}<span class="count">{count} · newest first · maximum 100</span></div>
{_journal_tools(query)}{logs}</section>
<section class="diagnostic-runtime" aria-labelledby="runtime-heading">{render_heading("Runtime details", "service-status", heading_id="runtime-heading")}
{runtime}</section>'''
    ssh_command = shlex.join([
        *([] if query.service == "t3code.service" else ["sudo"]),
        *_journal_command(query), "--output=short-iso", "--utc",
    ])
    header = f'''<header><p class="eyebrow">Inspect</p><h1>Service diagnostics</h1>
<p class="lede">Inspect runtime details and recent logs on <code>{html.escape(host)}</code>.</p></header>'''
    body = f'''<div class="diagnostic-controls"><form class="diagnostic-filters" method="get" action="/logs#diagnostic-results">
<div><label for="service-filter">Service</label><select id="service-filter" name="service">{_options(sources, query.service)}</select></div>
<div><label for="window-filter">Time window</label><select id="window-filter" name="window">{_options(WINDOWS, query.window)}</select></div>
<div><label for="priority-filter">Severity</label><select id="priority-filter" name="priority">{_options(PRIORITIES, query.priority)}</select></div>
<div><label for="message-filter">Message contains</label><input id="message-filter" name="search" type="search" maxlength="120" value="{html.escape(query.search, quote=True)}" placeholder="Optional text"></div>
<button name="load" value="1" type="submit">Load diagnostics</button></form>
<p class="endpoint">Search text appears in the URL. Only logs readable by the panel account are included. Review messages before sharing.</p></div>
{content}<div class="diagnostic-followup"><details><summary id="ssh-inspection">Continue inspection over SSH</summary>
<p>Run on this host for <code>{html.escape(query.service)}</code>. Load diagnostics to apply any filter edits to this command. System logs may require administrator access. User logs belong to the signed-in Linux user.</p>
<pre><code>{html.escape(ssh_command)}</code></pre></details>'''
    actions = ""
    if query.explicit_service or query.load:
        source = html.escape(query.service)
        if historical:
            actions = ('<a href="/jobs?load=1">View installed jobs</a>' if query.service in JOB_SERVICES else
                       '<a href="/services?load=1">View installed services</a>')
        elif query.service in JOB_SERVICES:
            actions = f'<a href="/jobs?load=1#job-{source}">Check timer and last run →</a>'
        else:
            actions = f'<a href="/services?load=1#service-{source}">Check current service status →</a>'
    if agent_tools:
        from common.service_tools.web_panel_agent_tools import tool_link

        actions += tool_link("logs", "Prepare agent log review", service=query.service, window=query.window, priority=query.priority)
    if actions:
        body += f'<nav class="catalog-nav" aria-label="Related checks">{actions}</nav>'
    if agent_tools:
        body += f'<p class="endpoint">Agent review · {html.escape(query.service)} · {WINDOWS[query.window]} · {PRIORITIES[query.priority]}. Message search text is excluded.</p>'
    body += '</div>'
    footer = '<footer><a href="#service-filter">↑ Back to filters</a><a href="/">Back to dashboard</a><span>Loaded on request · no automatic refresh</span></footer>'
    return render_document(
        client="enhance" if query.load else "static",
        title=f"Service diagnostics · {host}",
        style=style + STYLE,
        header=header,
        content=body,
        navigation=panel_navigation(current="logs") if navigation is None else navigation,
        footer=footer,
    )

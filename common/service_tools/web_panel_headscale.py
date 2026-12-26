"""Authenticated Headscale forms; all native access belongs to the root broker."""

from __future__ import annotations

import html
import time

from common.service_tools.web_panel_admin import _timestamp
from common.service_tools.web_panel_templates import render_document, render_heading
from lib.headscale.portal import ACCESS, CODE_LENGTH, validate_action
from lib.privilege_client import PrivilegeRequestRejected, exchange

STALE_CHECK_SECONDS = 3600
_STYLE = """
.headscale-actions { display:flex; flex-wrap:wrap; align-items:center; gap:8px; margin-top:12px; }
.headscale-actions form { margin:0; } .headscale-actions .refresh-link { margin:0; }
.headscale-code { max-width:22rem; }
.headscale-list h3 { margin:0; } .headscale-list { margin:12px 0; }
.headscale-list button { background:var(--panel); color:var(--accent); border:1px solid var(--line); }
.headscale-server .metric-value { font-size:1rem; }
"""


def submit(fields: dict[str, str]) -> dict:
    """Ask the broker for a review; nothing changes before its approval."""
    action = fields.get("action")
    if action == "register":
        if set(fields) != {"action", "user", "code"}:
            raise ValueError("Invalid Headscale fields")
        validate_action({"action": action, "user": fields["user"], "token": "0" * 32, "code": "0" * CODE_LENGTH})
        return exchange({"action": "headscale-register", "user": fields["user"], "code": fields["code"]}, timeout=9)
    return exchange({"action": "request", "operation": "headscale.admin", "parameters": validate_action(fields),
                     "reason": "Administrator requested Headscale action"})


def review_location(request: dict, *, integrated: bool) -> str:
    """Go straight to the decision this form asks for.

    Browsers refuse a form that redirects to a separate approval panel, because
    the page's own policy limits forms to this origin. That list links to it.
    """
    return "/requests/" + request["id"] if integrated else "/admin?view=requests"


def failure_message(error: Exception) -> str:
    if isinstance(error, PrivilegeRequestRejected):
        return str(error)
    return "The request was not confirmed. Check its status under Privilege approvals and the device list before trying again."


def _escape(value: object) -> str:
    return html.escape(str(value), quote=True)


def _metric(label: str, value: str, description: str, tone: str = "") -> str:
    return (f'<div class="metric"><dt>{label}</dt><dd><span class="metric-value {tone}">{value}</span>'
            f'<span class="metric-description">{description}</span></dd></div>')


def _render_server(server: dict | None) -> str:
    content = '<section class="headscale-server" aria-labelledby="headscale-server">' + render_heading("Server", "service-status", heading_id="headscale-server")
    if server is None:
        return content + '<p class="empty">Server details are unavailable. The device list below is current.</p></section>'
    for problem in server["problems"]:
        severity = "error" if problem["severity"] == "error" else "warning"
        content += f'<p class="event severity-{severity}">{_escape(problem["message"])}</p>'
    checked, problems = server["checked"], server["problems"]
    stale = checked is None or time.time() - checked > STALE_CHECK_SECONDS
    content += '<dl class="overview-grid">' + "".join((
        _metric("Self-check", "Not current" if stale else f"{len(problems)} to fix" if problems else "Passed",
                f"Last run: {_timestamp(checked)}" if checked else "It starts within 15 minutes of setup",
                "warning" if stale or problems else ""),
        _metric("Alerts", "On" if server["alerts"] else "Off",
                "Sent to this server’s notification destinations" if server["alerts"] else
                "Add a destination to this server’s setup with <code>--notify</code>", "" if server["alerts"] else "warning"),
        _metric("Last backup", _timestamp(server["backup"]) if server["backup"] else "None",
                "Stored on the controller. Run <code>basaltw headscale-manage backup</code> after adding devices",
                "" if server["backup"] else "warning"),
        _metric("Certificates", "Private" if server["certificates"] is None else
                f'Public on {server["certificates"]} machine{"" if server["certificates"] == 1 else "s"}',
                "Each device installs every machine’s certificate authority. Patch this server with "
                "<code>--headscale-certificates</code> to avoid that" if server["certificates"] is None else
                "Renewed here. Devices have nothing to install"),
        _metric("Access", _escape(server["access"].capitalize()), _escape(ACCESS.get(server["access"], ""))),
        _metric("Version", _escape(server["version"]),
                "Current reviewed version" if server["version"] == server["newest"] else
                f"Patch this server with <code>--headscale-upgrade</code> for {_escape(server['newest'])}"),
    )) + "</dl>"
    return content + "</section>"


def render(state, style: str, *, error: str = "") -> str:
    csrf = f'<input type="hidden" name="csrf" value="{_escape(state.csrf_token)}">'

    def form(action: str, inputs: str, label: str, css: str = "") -> str:
        return (f'<form{css} method="post" action="/actions/headscale">{csrf}'
                f'<input type="hidden" name="action" value="{action}">{inputs}<button>{label}</button></form>')

    def identity(record: dict) -> str:
        return f'<input type="hidden" name="id" value="{_escape(record["id"])}">'

    content = f'<p class="event severity-error" role="alert">{_escape(error)}</p>' if error else ""
    try:
        inventory = exchange({"action": "headscale-inspect"}, timeout=9)
        users, nodes, server = inventory["users"], inventory["nodes"], inventory["server"]
    except (OSError, ValueError, RuntimeError, KeyError):
        return _document(state, style, content + '<p class="empty">Headscale cannot be inspected. '
                         'Check the privilege broker and the Headscale service over SSH.</p>', "")
    names = {user["id"]: user["name"] for user in users}

    content += '<section aria-labelledby="headscale-add">' + render_heading("Add a device", "access", heading_id="headscale-add")
    if users:
        person = (f'<input type="hidden" name="user" value="{_escape(users[0]["id"])}">' if len(users) == 1 else
                  '<label>Person<select name="user">' + "".join(
                      f'<option value="{_escape(user["id"])}">{_escape(user["name"])}</option>' for user in users) + "</select></label>")
        content += ("<p>Connect the device to this server in Tailscale. Its sign-in page shows an Auth ID. "
                    "Read the code from the device itself, because anyone can open a sign-in page here.</p>"
                    + form("register", person + f'<label class="headscale-code">Last {CODE_LENGTH} characters of the Auth ID'
                           f'<input name="code" required minlength="{CODE_LENGTH}" maxlength="1024" autocomplete="off" '
                           'autocapitalize="none" spellcheck="false"></label>', "Review device", ' class="diagnostic-filters"'))
    else:
        content += "<p>Create a person below first. Each device belongs to one.</p>"
    content += "</section>" + _render_server(server)

    base = server["base_domain"] if server else ""
    content += ('<section aria-labelledby="headscale-devices">' + render_heading("Devices", "dashboard", heading_id="headscale-devices")
                + '<p class="endpoint">Links to agent machines work on devices that run Tailscale.</p>'
                + ("" if nodes else '<p class="empty">No device has joined yet.</p>') + '<div class="event-list headscale-list">')
    for node in sorted(nodes, key=lambda node: (not node["online"], node["hostname"])):
        owner = names.get(node["user_id"], "Unknown person") if node["user_id"] else ", ".join(node["tags"])
        expiry = f'Needs a new approval after {_escape(node["expiry"])}' if node["expiry"] else "Stays signed in"
        content += (f'<article class="event"><div class="event-head"><h3>{_escape(node["hostname"])}</h3>'
                    f'<span class="card-status {"ready" if node["online"] else "unchecked"}">{"Online" if node["online"] else "Offline"}</span></div>'
                    f'<p class="event-meta">{_escape(owner)} · {_escape(", ".join(node["addresses"]))} · {expiry} · ID {_escape(node["id"])}</p>'
                    '<div class="headscale-actions">')
        if base and "tag:agent" in node["tags"]:
            content += (f'<a class="refresh-link" href="https://{_escape(node["given_name"] or node["hostname"])}.{_escape(base)}/" target="_blank" '
                        'rel="noopener noreferrer">Open panel ↗</a>')
        if node["user_id"]:
            content += form("node_expire", identity(node), "Review sign-out")
        content += form("node_delete", identity(node), "Review removal") + "</div></article>"
    content += "</div></section>"

    content += '<section aria-labelledby="headscale-people">' + render_heading("People", "login", heading_id="headscale-people") + '<div class="event-list headscale-list">'
    for user in users:
        owned = sum(node["user_id"] == user["id"] for node in nodes)
        content += (f'<article class="event"><h3>{_escape(user["name"])}</h3><p class="event-meta">'
                    f'{owned} device{"" if owned == 1 else "s"} · ID {_escape(user["id"])}</p>')
        content += ('<p class="event-meta">Remove their devices before deleting this person.</p>' if owned else
                    '<div class="headscale-actions">' + form("users_delete", identity(user), "Review deletion") + "</div>") + "</article>"
    content += "</div>" + form("users_create", '<label class="headscale-code">New person<input name="name" required maxlength="32" '
                               'pattern="[a-z][a-z0-9_\\-]*" title="Lowercase letters, digits, - and _" autocomplete="off" '
                               'autocapitalize="none"></label>', "Review person", ' class="diagnostic-filters"') + "</section>"
    return _document(state, style, content, server["endpoint"].removeprefix("https://") if server else "")


def _document(state, style: str, content: str, network: str) -> str:
    header = ('<header><p class="eyebrow">Network administration</p><h1>Headscale</h1>'
              + (f"<p>{_escape(network)}</p>" if network else "")
              + '<p>Each change opens a review. Nothing changes until you approve it there.</p></header>')
    return render_document(title="Headscale", style=style + _STYLE, header=header, content=content,
                           navigation=state.navigation("headscale"), footer='<footer>Managed by Basaltwater</footer>')

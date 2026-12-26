#!/usr/bin/env python3
"""Isolated approval reviews for the main panel and optional standalone HTTPS UI."""

from __future__ import annotations

from collections import deque
from datetime import datetime, timezone
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, HTTPServer
import html
import json
import os
import pwd
import secrets
import socket
import socketserver
import ssl
import struct
import sys
import time
import threading
from urllib.parse import parse_qs, urlsplit

if __name__ == "__main__" and not __package__:
    sys.path.insert(0, "/opt/basaltwater")

from lib.privilege_auth import authenticate, validate_auth
from lib.admin_actions import ADMIN_ACTIONS, action_spec
from lib.data_actions import DATA_ACTIONS
from lib.privilege_client import PrivilegeRequestRejected, exchange
from lib.privilege_execution import JOB_ACTIVE_STATES, JOB_OPERATIONS, MAX_REQUEST_PAGE
from lib.secret_store import SecretError
from lib.privilege_policy import APPROVAL_SOCKET, ID_PATTERN, PANEL_APPROVAL_SOCKET, canonical, load_policy
from common.service_tools.web_panel_templates import BRAND_PALETTES, render_favicon
from common.service_tools.privilege_approval_admin import ADMIN_PREFIX, admin_action, approve_review, render_catalog, render_review
from common.service_tools.privilege_approval_secrets import REVEAL_SECONDS, Pages, Reply, body_limit, handles, parse_form
from common.service_tools.privilege_secret_views import (
    PREFIX as SECRETS_PREFIX, SCRIPT as SECRETS_SCRIPT, SCRIPT_SOURCE, STYLE as SECRETS_STYLE, render_secret_outcome, render_secret_review,
    section_header,
)
from common.service_tools.privilege_secrets import OPERATIONS as SECRET_OPERATIONS
from common.service_tools.privilege_approval_jobs import (
    JOB_STYLE, LOG_REFRESH_SECONDS, collect_log, parse_log_query, render_job_review, render_job_status, render_log,
)

STYLE = ":root{" + ";".join(f"--{name}:{value}" for name, value in BRAND_PALETTES["light"].items()) + """;
--divider:#cfdadf;--section-ink:var(--sea);--section-soft:var(--sea-soft)}
body{font:17px system-ui,sans-serif;color:#172a3a;background:#eef2f5;margin:0;overflow-wrap:anywhere}
main{max-width:850px;margin:3rem auto;padding:2rem;background:white;border-radius:12px}
h1{margin-top:0}a{color:#145c93}code,pre{overflow-wrap:anywhere;white-space:pre-wrap}
dt{font-weight:650;margin-top:1rem}dd{margin:.3rem 0}button{font:inherit;padding:.7rem 1.2rem;
margin:.5rem .5rem 0 0;border:1px solid #36526a;border-radius:6px;cursor:pointer}
button[value=approve]{background:#184f73;color:white}.notice{border-left:4px solid #d49828;padding:1rem;background:#fff6e5}
li{margin:1rem 0}.muted{color:#4d6070}footer{margin-top:2rem;font-size:.85rem}
main:has(.secret-page){max-width:1120px;line-height:1.5}main>.secret-header{margin-bottom:20px}
nav.data-tabs{border-bottom:1px solid var(--divider)}nav.data-tabs a{padding:8px 12px;border-radius:7px;color:var(--muted);font-size:.86rem;font-weight:600}
nav.data-tabs a:is(:hover,[aria-current]){background:var(--section-soft);color:var(--section-ink)}nav.data-tabs a[aria-current]{box-shadow:inset 0 -3px var(--section-ink)}
"""

REVIEW_STYLE = """
.approval-tasks{list-style:none;padding:0;display:grid;gap:12px}.approval-tasks li{margin:0}
.approval-task{display:flex;flex-direction:column;gap:6px;padding:16px;border:1px solid #8798a5;
border-radius:8px;text-decoration:none;min-height:44px}.approval-task span{color:inherit;font-size:.9rem}
.approval-task:hover{background:#dceaf2}.approval-task:focus-visible,button:focus-visible,a:focus-visible{outline:3px solid #3987ba;outline-offset:3px}
.approval-option{display:flex;align-items:baseline;gap:10px;min-height:44px;padding:12px;cursor:pointer}
.approval-option input{flex:none}.approval-buttons{display:flex;flex-wrap:wrap;align-items:center;gap:18px;margin:16px 0}
.approval-buttons button{min-height:44px}.approval-details{margin-top:24px}.approval-details summary{cursor:pointer;padding:12px 0}
fieldset{border:1px solid #8798a5;border-radius:8px;padding:8px}legend{padding:0 8px}
@media(max-width:600px){main{margin:0;padding:20px;border-radius:0}button{white-space:normal}.approval-buttons button{width:100%}}
""" + JOB_STYLE + SECRETS_STYLE

CONFIRM_FIELD = "confirm"
OPERATION_TITLES = {"software.install": "Install agent software", "command.run": "Run privileged command",
                    "script.run": "Run privileged script", "service.restart": "Restart service",
                    "system.reboot": "Restart host", "secret.grant": "Allow use of secrets",
                    "secret.archive": "Archive secrets", "headscale.admin": "Change the private network"}
ACTIVE_STATES = {"pending", "approved", "awaiting_controller", "saving", "ready", "executing", *JOB_ACTIVE_STATES}
REQUEST_PAGES = {"", "log", "log.txt", "stop"}


def page(content: str, *, title: str = "Privilege approvals", header: str = "") -> str:
    return ('<!doctype html><html lang="en"><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            '<link rel="icon" href="/favicon.svg" type="image/svg+xml">'
            '<title>' + html.escape(title) + ' · basaltwater</title><style>' + STYLE + REVIEW_STYLE + '</style>'
            '<main>' + (header or '<h1>' + html.escape(title) + '</h1>') + content +
            '<footer>Approve from your own device. Keep this password out of the agent VM’s browser and chat.</footer></main></html>')


def confirmation(label: str) -> str:
    """Require a tick before the button, so one disguised click cannot approve."""
    return (f'<label class="approval-option"><input type="checkbox" name="{CONFIRM_FIELD}" value="1" required> '
            f'<span>{html.escape(label)}</span></label>')


def top_level_load(headers, origin: str) -> bool:
    """Tell a page the user opened from a request made by another page's script.

    The ordinary panel runs as the requesting account on this same origin, so
    its scripts must never read a review. Browsers set these headers themselves
    and scripts cannot change them. They are omitted over plain HTTP, where a
    review has no protection from the network either.
    """
    if headers.get_all("Service-Worker"):
        return False
    fetch = headers.get_all("Sec-Fetch-Mode"), headers.get_all("Sec-Fetch-Dest")
    return fetch == (["navigate"], ["document"]) or fetch == (None, None) and origin.startswith("http://")


def csrf(secret: bytes, request: dict, username: str, purpose: str = "decide") -> str:
    """Bind a form to one request, its reviewed plan, the approver and the form's purpose."""
    fields = [request["id"], request["digest"], username] + ([] if purpose == "decide" else [purpose])
    return hmac.new(secret, canonical(fields).encode(), hashlib.sha256).hexdigest()


def render_request(request: dict, token: str, *, integrated: bool = False, stop_token: str = "") -> str:
    escape = lambda value: html.escape(str(value), quote=True)
    plan = request["plan"]
    expires = datetime.fromtimestamp(request["expires"], timezone.utc).strftime("%d %b %Y, %H:%M UTC")
    title = (ADMIN_ACTIONS.get(plan["parameters"].get("action"), {}).get("title", "Administration job")
             if plan["operation"] == "admin.run" else
             DATA_ACTIONS[plan["parameters"]["action"]][0] if plan["operation"] == "data.run" else
             OPERATION_TITLES.get(plan["operation"], "Review privilege request"))
    listing = "/approvals" if integrated else "/"
    content = f'<p><a href="{listing}">All requests</a></p>'
    content += f'<p class="approval-state" role="status"><strong>Status: {escape(request["state"])}</strong></p>'
    effect = DATA_ACTIONS[plan["parameters"]["action"]][1] if plan["operation"] == "data.run" else plan["effect"]
    content += '<p class="notice">' + escape(effect) + '</p>'
    # Keep the exact executable arguments or script visible for general job reviews.
    if plan["operation"] in JOB_OPERATIONS:
        if request["reason"]:
            content += '<p><strong>Requester’s reason</strong><br>' + escape(request["reason"]) + '</p>'
        if plan["operation"] == "command.run":
            content += '<h3>Exact command arguments</h3><pre>' + escape(canonical(plan["argv"])) + '</pre>'
        content += render_job_review(plan)
    elif plan["operation"] == "software.install":
        info, params = plan["software"], plan["parameters"]
        command = f'basaltw agent software plan --{params["kind"]} {params["name"]}'
        packages = ''.join('<li>' + escape(f'{row["package"]} {row["version"]} ({", ".join(row["sources"])})')
                           + '</li>' for row in info["packages"])
        content += '<h3>Debian software selection</h3><p>' + escape(", ".join(info["requested"])) + '</p>'
        if packages:
            content += f'<p>Showing {len(info["packages"])} of {info["changes"]} package changes.</p><ul>{packages}</ul>'
        content += ('<p>Inspect the complete transaction on the target and match its package digest.</p><pre>'
                    + escape(command) + '</pre><code>' + escape(info["package_digest"]) + '</code>')
        if params["scope"] == "saved":
            content += ('<p>Rebuild configuration saved on the controller.</p>' if request["saved_for_rebuild"] else
                        '<p>The owning controller must synchronize this selection before installation.</p>')
        if request["applied"]:
            content += '<p>Installation verified on the target.</p>'
    elif plan["operation"] == "data.run":
        parameters = plan["parameters"]
        labels = (("Scrub root", "directory"), ("Parity directory", "database"), ("Independent copy", "backup"))
        content += '<dl class="approval-facts">' + ''.join(
            f'<div><dt>{label}</dt><dd>{escape(parameters[key])}</dd></div>'
            for label, key in labels if parameters.get(key)) + '</dl>'
        targets = parameters.get("items", [{"file": parameters.get("file", "")}])
        content += f'<section class="approval-targets"><h2>{len(targets)} reviewed file' + ('s' if len(targets) != 1 else '') + '</h2><ol>'
        content += ''.join('<li>' + escape(item["file"]) + '</li>' for item in targets) + '</ol></section>'
        if integrated:
            content += '<p><a href="/shares-data?view=scrubs#recovery-status">View recovery activity and worker results</a></p>'
    elif plan["operation"] in SECRET_OPERATIONS:
        content += render_secret_review(plan, request["reason"])
    elif plan["operation"] == "service.restart":
        content += '<dl class="approval-facts"><div><dt>Service</dt><dd>' + escape(plan["parameters"]["unit"]) + '</dd></div></dl>'
    elif plan["operation"] not in {"admin.run", "headscale.admin"} and plan["parameters"]:
        content += '<h3>Action parameters</h3><pre>' + escape(json.dumps(plan["parameters"], indent=2)) + '</pre>'
    if request["state"] == "pending":
        content += f'<p class="muted">Approve before {escape(expires)}.</p>'
    if plan["operation"] in JOB_OPERATIONS:
        content += render_job_status(request, stop_token)
    elif plan["operation"] in SECRET_OPERATIONS:
        content += render_secret_outcome(request)
    elif request.get("execution") and not (plan["operation"] == "data.run" and request["state"] == "dispatched"):
        execution = request["execution"]
        content += '<p>Exit code: ' + escape(execution["exit_code"]) + ' · ' + escape(execution["failure"] or
                    ("Dispatched; check job status for completion." if request["state"] == "dispatched" else "Completed")) + '</p>'
    if request["state"] == "pending":
        content += (f'<form class="approval-buttons" method="post" action="/requests/{request["id"]}">'
                    f'<input type="hidden" name="csrf" value="{escape(token)}">'
                    f'<input type="hidden" name="digest" value="{escape(request["digest"])}">'
                    + confirmation("I reviewed this request") +
                    '<button name="decision" value="approve">' + ("Approve" if plan["operation"] in SECRET_OPERATIONS else "Approve once") + '</button>'
                    '<button name="decision" value="deny" formnovalidate>Deny</button></form>')
    else:
        content += f'<p><a href="/requests/{request["id"]}">Refresh request status</a>'
        if integrated and plan["operation"] == "admin.run":
            content += ' · <a href="/admin?view=activity">View latest maintenance activity</a>'
        if integrated and plan["operation"] == "headscale.admin":
            content += ' · <a href="/headscale">Back to Headscale</a>'
        content += '</p>'
    # The script is shown in full above; keep the remaining parameters here.
    parameters = {key: value for key, value in plan["parameters"].items()
                  if not (plan["operation"] == "script.run" and key == "script")}
    fields = [("Machine identity", plan["machine"]), ("Requesting account UID", plan["uid"]),
              ("Operation", plan["operation"]), ("Command", canonical(plan["argv"])),
              ("Parameters", json.dumps(parameters, indent=2)),
              ("Review window", f'{round(request["expires"] - request["created"])} seconds')]
    if plan["operation"] == "data.run":
        fields.append(("Execution rules", plan["effect"]))
        if execution := request.get("execution"):
            fields.extend((("Dispatch exit code", execution["exit_code"]), ("Dispatch failure", execution["failure"] or "None")))
    content += '<details class="approval-details"><summary>Technical details and request context</summary><dl>'
    content += ''.join(f'<dt>{escape(label)}</dt><dd>{escape(value)}</dd>' for label, value in fields)
    content += '</dl>'
    if plan["operation"] not in JOB_OPERATIONS | SECRET_OPERATIONS:
        content += '<p class="notice">Agent-provided explanation (untrusted): ' + escape(request["reason"]) + '</p>'
    content += '</details>'
    return approval_page(content, integrated=integrated, title=title)


def approval_page(content: str, *, integrated: bool = False, title: str = "Privilege approvals", section: str = "approvals",
                  header: str = "") -> str:
    if integrated:
        from common.service_tools.web_panel_approval import render_approval_page

        return render_approval_page(content, title=title, section=section, header=header)
    return page(content, title=title, header=header)


def render_queue(records: list[dict], *, page_number: int = 0, more: bool = False, running_jobs: int = 0) -> str:
    active, recent = [], []
    for row in records:
        operation, target = row["operation"], row.get("target", "")
        title = (ADMIN_ACTIONS.get(target, {}).get("title", "Administration job") if operation == "admin.run" else
                 OPERATION_TITLES.get(operation, operation) + (": " + target if target else ""))
        item = (f'<li><a class="approval-task" href="/requests/{row["id"]}"><strong>{html.escape(title)}</strong>'
                f'<span>{html.escape(row["state"])} · UID {row["uid"]}</span></a></li>')
        (active if row["state"] in ACTIVE_STATES else recent).append(item)
    content = f'<p class="muted">{running_jobs} job{"s" if running_jobs != 1 else ""} running.</p>' if running_jobs else ""
    if page_number:
        content += '<h2>Older requests</h2>' + ('<ul class="approval-tasks">' + ''.join(active + recent) + '</ul>'
                                                if records else '<p>No older requests.</p>')
    else:
        content += '<h2>Active requests</h2>' + ('<ul class="approval-tasks">' + ''.join(active) + '</ul>' if active else '<p>No active approval requests.</p>')
        if recent:
            content += '<h2>Recent history</h2><ul class="approval-tasks">' + ''.join(recent[:3]) + '</ul>'
            if len(recent) > 3:
                content += f'<details><summary>Show {len(recent) - 3} older requests</summary><ul class="approval-tasks">' + ''.join(recent[3:]) + '</ul></details>'
    links = ([f'<a href="?page={page_number - 1}">Newer requests</a>' if page_number > 1 else '<a href="?">Newer requests</a>']
             if page_number else []) + ([f'<a href="?page={page_number + 1}">Older requests</a>'] if more else [])
    if links:
        content += '<p class="approval-nav">' + ''.join(links) + '</p>'
    return content


def browser_origin(origin: str) -> str:
    """Use the origin serialization browsers send, including default ports."""
    parsed = urlsplit(origin)
    default = 443 if parsed.scheme == "https" else 80
    host = f"[{parsed.hostname}]" if ":" in parsed.hostname else parsed.hostname
    return f"{parsed.scheme}://{host}" + (f":{parsed.port}" if parsed.port != default else "")


class ApprovalHandler(BaseHTTPRequestHandler):
    server_version = "basaltwater-approval"
    sys_version = ""

    def log_message(self, format, *args):
        # Never log Authorization, request bodies, or URLs containing request IDs.
        pass

    def setup(self):
        self.request.settimeout(5)
        super().setup()

    def respond(self, status: int, content: str | bytes, *, challenge: bool = False, location: str | None = None,
                content_type: str = "text/html; charset=utf-8", headers: tuple[tuple[str, str], ...] = (), script: str = ""):
        payload = content if isinstance(content, bytes) else content.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        for name, value in headers:
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        # no-referrer makes Chromium send Origin: null on form POSTs.
        # Preserve same-origin form provenance without leaking URLs cross-origin.
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        # Another page that opens this one must not keep a handle to it.
        self.send_header("Cross-Origin-Opener-Policy", "same-origin")
        self.send_header("Content-Security-Policy", "default-src 'none'; " + (f"script-src {script}; " if script else "") + "img-src 'self'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'")
        self.send_header("Connection", "close")
        if challenge:
            self.send_header("WWW-Authenticate", 'Basic realm="basaltwater privilege approvals", charset="UTF-8"')
        if location:
            self.send_header("Location", location)
        self.end_headers()
        self.wfile.write(payload)
        self.close_connection = True

    def authorized(self) -> bool:
        self.approval_origin = self.server.origin
        if self.server.integrated:
            _pid, uid, _gid = struct.unpack("3i", self.request.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
            if uid != self.server.proxy_uid or self.headers.get_all("X-Basaltwater-User") != [self.server.auth["username"]]:
                self.respond(403, self.page("<p>Authenticated panel proxy required.</p>"))
                return False
            hosts = self.headers.get_all("Host") or []
            origin = next((value for value in self.server.origins if hosts == [urlsplit(value).netloc]), None)
            if origin is None:
                self.respond(400, self.page("<p>Incorrect approval host.</p>"))
                return False
            self.approval_origin = origin
            if not top_level_load(self.headers, origin):
                self.respond(403, self.page("<p>Open this page directly in your browser. "
                                            "Another page cannot load it for you.</p>"))
                return False
            return True
        if self.headers.get_all("Host") != [urlsplit(self.server.origin).netloc]:
            self.respond(400, page("<p>Incorrect approval host.</p>"))
            return False
        now = time.monotonic()
        while self.server.failures and self.server.failures[0] < now - 60:
            self.server.failures.popleft()
        if len(self.server.failures) >= 20:
            self.respond(429, page("<p>Too many unsuccessful logins. Retry in one minute.</p>"))
            return False
        headers = self.headers.get_all("Authorization") or []
        if len(headers) != 1 or not authenticate(headers[0], self.server.auth):
            if headers:
                self.server.failures.append(now)
            self.respond(401, page("<p>Sign in with the separate approval password.</p>"), challenge=True)
            return False
        return True

    def page(self, content: str, *, title: str = "Privilege approvals", section: str = "approvals", header: str = "") -> str:
        return approval_page(content, integrated=self.server.integrated, title=title, section=section, header=header)

    def request_route(self) -> tuple[str, str, str]:
        """Split /requests/ID[/log|/log.txt|/stop][?query]; only the log view takes a query."""
        path, _, query = self.path.partition("?")
        prefix = "/requests/"
        identifier, _, page = (path[len(prefix):] if path.startswith(prefix) else "").partition("/")
        if not ID_PATTERN.fullmatch(identifier) or page not in REQUEST_PAGES or query and page != "log":
            raise ValueError("Request not found")
        return identifier, page, query

    def serve_secrets(self) -> None:
        """Answer one Secrets page. Values are only ever in this response, never in its address or a log."""
        try:
            if not self.approval_origin.startswith("https://"):
                raise PrivilegeRequestRejected("Secrets need HTTPS. Set the panel up with HTTPS to use this page")
            pages = Pages(self.server, self.path)
            reply = pages.post(self.read_form()) if self.command == "POST" else pages.get()
        except (PrivilegeRequestRejected, SecretError) as exc:
            reply = Reply(content=f'<p class="notice" role="alert">{html.escape(str(exc))}.</p><p><a href="{SECRETS_PREFIX}">All secrets</a></p>',
                          status=409)
        except (OSError, ValueError):
            reply = Reply(content='<p class="notice" role="alert">This page is unavailable. Check the list before repeating a change.</p>'
                          f'<p><a href="{SECRETS_PREFIX}">All secrets</a></p>', status=409)
        if reply.location:
            self.respond(303, "", location=reply.location)
        elif reply.data is not None:
            self.respond(200, reply.data, content_type="application/octet-stream",
                         headers=(("Content-Disposition", f'attachment; filename="{reply.filename}"'),))
        else:
            headers = (("Refresh", f"{REVEAL_SECONDS}; url={reply.return_to}"),) if reply.return_to else ()
            content = self.page(reply.content + (f"<script>{SECRETS_SCRIPT}</script>" if reply.script else ""), title=reply.title, section="secrets",
                                header=reply.header or section_header())
            self.respond(reply.status, content, headers=headers, script=SCRIPT_SOURCE if reply.script else "")

    def read_form(self) -> dict[str, bytes]:
        types, lengths = self.headers.get_all("Content-Type") or [], self.headers.get_all("Content-Length") or []
        if len(types) != 1 or len(lengths) != 1 or not lengths[0].isdigit() or self.headers.get_all("Transfer-Encoding") is not None:
            raise ValueError("Invalid form")
        if not 0 < int(lengths[0]) <= body_limit(self.path):
            raise SecretError("That is larger than this page accepts")
        body = self.rfile.read(int(lengths[0]))
        if len(body) != int(lengths[0]) or self.headers.get_all("Origin") != [self.approval_origin]:
            raise ValueError("Cross-origin or incomplete form")
        return parse_form(types[0], body)

    def listing_page(self) -> int | None:
        """Return the list page number for the list path, or None for another path."""
        path, _, query = self.path.partition("?")
        if path != ("/approvals" if self.server.integrated else "/"):
            return None
        if not query:
            return 0
        name, separator, value = query.partition("=")
        if (name != "page" or not separator or not value.isascii() or not value.isdigit()
                or len(value) > len(str(MAX_REQUEST_PAGE))):
            raise ValueError("Invalid page")
        return int(value)

    def do_GET(self):
        if not self.authorized():
            return
        if self.path == "/favicon.svg":
            self.respond(200, render_favicon(), content_type="image/svg+xml")
            return
        if handles(self.path):
            self.serve_secrets()
            return
        headers: tuple[tuple[str, str], ...] = ()
        try:
            if self.path == "/approvals/admin":
                content = self.page(render_catalog(self.server), title="Host actions")
            elif self.path.startswith(ADMIN_PREFIX):
                action = admin_action(self.path)
                content = self.page(render_review(self.server, action), title=action_spec(action)["title"])
            elif (page_number := self.listing_page()) is not None:
                listing = self.server.exchange({"action": "list", "page": page_number} if page_number else {"action": "list"})
                content = self.page(('<p><a href="/admin">Host actions</a></p>' if self.server.integrated else
                                     f'<p><a href="/approvals/admin">Host actions</a> · <a href="{SECRETS_PREFIX}">Secrets</a></p>') +
                                    '<p>Review the exact action, effects and expiry before deciding. '
                                    'Approval permits one execution attempt.</p>'
                                    + render_queue(listing["requests"], page_number=page_number,
                                                   more=listing.get("more") is True,
                                                   running_jobs=listing.get("running_jobs") or 0))
            else:
                identifier, page, query = self.request_route()
                if page == "stop":
                    raise ValueError("Use the stop form")
                if page == "log.txt":
                    text = collect_log(self.server.exchange, identifier)
                    self.respond(200, text, content_type="text/plain; charset=utf-8", headers=(
                        ("Content-Disposition", f'attachment; filename="privilege-job-{identifier}.log"'),))
                    return
                request = self.server.exchange({"action": "status", "id": identifier})
                username = self.server.auth["username"]
                stop_token = csrf(self.server.secret, request, username, "stop")
                if page == "log":
                    position = parse_log_query(query)
                    chunk = self.server.exchange({"action": "log", "id": identifier, **position})
                    content = self.page(render_log(identifier, chunk, stop_token, follow=not query),
                                        title="Job output")
                    if not query and chunk["state"] in {"executing", *JOB_ACTIVE_STATES}:
                        headers = (("Refresh", str(LOG_REFRESH_SECONDS)),)
                else:
                    content = render_request(request, csrf(self.server.secret, request, username),
                                             integrated=self.server.integrated, stop_token=stop_token)
            self.respond(200, content, headers=headers)
        except (OSError, ValueError):
            listing = "/approvals" if self.server.integrated else "/"
            self.respond(503, self.page('<p>Request unavailable. No approval was submitted.</p>'
                                       + f'<p><a href="{listing}">Check existing requests</a></p>'))

    def do_POST(self):
        if not self.authorized():
            return
        if handles(self.path):
            self.serve_secrets()
            return
        request_id = None
        page = ""
        try:
            direct_action = admin_action(self.path) if self.path.startswith(ADMIN_PREFIX) else None
            if direct_action is None:
                request_id, page, query = self.request_route()
                if page not in {"", "stop"} or query:
                    raise ValueError("Request not found")
            if (self.headers.get_all("Content-Type") != ["application/x-www-form-urlencoded"]
                or self.headers.get_all("Transfer-Encoding") is not None or len(self.headers.get_all("Content-Length") or []) != 1):
                raise ValueError("Invalid form")
            length = int(self.headers["Content-Length"])
            if not 0 < length <= 2048:
                raise ValueError("Invalid form size")
            # Consume the bounded body before rejecting its origin. Closing a
            # Unix proxy connection with unread data can reset the response.
            body = self.rfile.read(length)
            if len(body) != length:
                raise ValueError("Incomplete approval form")
            form = parse_qs(body.decode("utf-8"), strict_parsing=True, max_num_fields=4)
            if self.headers.get_all("Origin") != [self.approval_origin]:
                raise ValueError("Cross-origin approval rejected")
            if direct_action is not None:
                request = approve_review(self.server, direct_action, form)
                self.respond(303, "", location="/requests/" + request["id"])
                return
            if page == "stop":
                if set(form) != {"csrf", "stop"} or len(form["csrf"]) != 1 or form["stop"] != ["1"]:
                    raise ValueError("Invalid form fields")
                request = self.server.exchange({"action": "status", "id": request_id})
                expected = csrf(self.server.secret, request, self.server.auth["username"], "stop")
                if not hmac.compare_digest(form["csrf"][0].encode(), expected.encode()):
                    raise ValueError("Invalid stop token")
                self.server.exchange({"action": "stop", "id": request_id, "actor": self.server.auth["username"]})
                self.respond(303, "", location=f"/requests/{request_id}/log")
                return
            confirmed = form.pop(CONFIRM_FIELD, None)
            if set(form) != {"csrf", "digest", "decision"} or any(len(v) != 1 for v in form.values()):
                raise ValueError("Invalid form fields")
            request = self.server.exchange({"action": "status", "id": request_id})
            expected = csrf(self.server.secret, request, self.server.auth["username"])
            if not hmac.compare_digest(form["csrf"][0].encode(), expected.encode()) or form["decision"][0] not in {"approve", "deny"}:
                raise ValueError("Invalid decision token")
            if form["decision"][0] == "approve" and confirmed != ["1"]:
                raise ValueError("Approval was not confirmed")
            self.server.exchange({"action": "decide", "id": request_id, "digest": form["digest"][0],
                                  "approve": form["decision"][0] == "approve", "actor": self.server.auth["username"]})
            self.respond(303, "", location="/requests/" + request_id)
        except (OSError, ValueError):
            recovery = (f'<p><a href="/requests/{request_id}">Check request status</a></p>'
                        if request_id else "")
            listing = "/approvals" if self.server.integrated else "/"
            message = ("<p>The stop request was not confirmed. The job may have finished already; check its status.</p>"
                       if page == "stop" else "<p>Approval was not confirmed. Check its status before taking further action.</p>")
            self.respond(409, self.page(message + recovery + f'<p><a href="{listing}">All requests</a></p>'))


class ApprovalServer(HTTPServer):
    """Bounded sequential server: one password verification or broker call at a time."""
    def __init__(self, address, auth, origin, exchange_function=None, *, integrated=False):
        self.integrated = integrated
        self.auth = auth if integrated else validate_auth(auth)
        self.origin = origin
        self.secret = secrets.token_bytes(32)
        self.failures = deque(maxlen=20)
        self.admin_tickets = {}
        self.secret_import = None  # One parsed file, awaiting confirmation.
        self.exchange = exchange_function or (lambda message: exchange(message, APPROVAL_SOCKET))
        super().__init__(address, ApprovalHandler)

    def get_request(self):
        connection, address = super().get_request()
        connection.settimeout(5)
        try:
            if hasattr(self, "tls"):
                connection = self.tls.wrap_socket(connection, server_side=True)
            return connection, address
        except OSError:
            connection.close()
            raise

    def handle_error(self, request, client_address):
        # Navigating away may close a browser connection during a response.
        # Approval acceptance remains recorded independently of that connection.
        if isinstance(sys.exception(), (BrokenPipeError, ConnectionResetError)):
            return
        print("Approval connection failed", file=sys.stderr)


class PanelApprovalServer(ApprovalServer):
    """Only Nginx's UID may forward authenticated panel requests here."""
    address_family = socket.AF_UNIX

    def __init__(self, path, origins, username, proxy_uid, proxy_gid, exchange_function=None):
        self.proxy_uid = proxy_uid
        self.origins = tuple(browser_origin(value) for value in origins)
        super().__init__(path, {"username": username}, self.origins[0], exchange_function, integrated=True)
        os.chown(path, -1, proxy_gid)
        os.chmod(path, 0o660)

    def server_bind(self):
        socketserver.UnixStreamServer.server_bind(self)


def main():
    if os.geteuid() == 0:
        raise SystemExit("Approval web service must not run as root")
    policy = load_policy()
    panel_origin = os.environ.get("BASALTWATER_PANEL_ORIGIN")
    if panel_origin:
        proxy = pwd.getpwnam("www-data")
        if os.path.lexists(PANEL_APPROVAL_SOCKET):
            os.unlink(PANEL_APPROVAL_SOCKET)
        panel = PanelApprovalServer(PANEL_APPROVAL_SOCKET,
                                    os.environ.get("BASALTWATER_PANEL_ORIGINS", panel_origin).split(","),
                                    os.environ["BASALTWATER_PANEL_USER"], proxy.pw_uid, proxy.pw_gid)
        if os.environ.get("BASALTWATER_STANDALONE", "1") == "0":
            panel.serve_forever()
            return
        threading.Thread(target=panel.serve_forever, daemon=True).start()
    credentials = os.environ["CREDENTIALS_DIRECTORY"]
    with open(os.path.join(credentials, "auth"), encoding="utf-8") as source:
        auth = json.load(source)
    standalone_origin = os.environ.get("BASALTWATER_STANDALONE_ORIGIN", policy["origin"])
    origin = urlsplit(standalone_origin)
    # Bind IPv6 dual-stack where supported so IPv4 and IPv6 origins both work.
    class DualStackServer(ApprovalServer):
        address_family = socket.AF_INET6

        def server_bind(self):
            self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
            super().server_bind()

    if socket.has_dualstack_ipv6():
        server = DualStackServer(("::", origin.port), auth, standalone_origin)
    else:
        server = ApprovalServer(("0.0.0.0", origin.port), auth, standalone_origin)
    server.tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server.tls.minimum_version = ssl.TLSVersion.TLSv1_2
    server.tls.load_cert_chain(os.path.join(credentials, "cert"), os.path.join(credentials, "key"))
    server.serve_forever()


if __name__ == "__main__":
    main()

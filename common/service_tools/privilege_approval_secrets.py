"""The Secrets pages, served by the approval identity beside privilege reviews.

Pages show names and descriptions. A value appears only in the answer to a
reveal or an export, each of which the broker logs first.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import hmac
import html
import re
import secrets
import time
from urllib.parse import parse_qs, parse_qsl, urlencode

from common.service_tools.privilege_secrets import count, period
from common.service_tools.web_panel_templates import render_icon
from lib.privilege_client import PrivilegeRequestRejected
from lib.privilege_policy import ID_PATTERN, canonical
from lib.secret_formats import MAX_IMPORT_BYTES, add_all, backup, collect, encrypt, existing, parse, to_csv
from lib.secret_store import KIND_LABELS, KINDS, LEVEL_LIMITS, LEVEL_SUMMARIES, LEVELS, SecretError, decode, encode, is_agent
from lib.secret_tools import totp_code

PREFIX = "/secrets"
MAX_FORM_BYTES = 128 * 1024
MAX_IMPORT_FORM_BYTES = MAX_IMPORT_BYTES + MAX_FORM_BYTES
IMPORT_SECONDS = 600
REVEAL_SECONDS = 120
ACTIONS = ("edit", "reveal", "archive", "restore", "previous", "delete")
SECTIONS = ("new", "import", "export", "groups", "log", "end")
GRANT_LIMITS = ((900, "15 minutes"), (3600, "1 hour"), (8 * 3600, "8 hours"), (86400, "1 day"))
LIFETIMES = ((86400, "1 day"), (7 * 86400, "7 days"), (30 * 86400, "30 days"), (90 * 86400, "90 days"), (365 * 86400, "1 year"))
FIELD_LABELS = {"password": "Password", "totp": "One-time code seed", "notes": "Private notes", "value": "Value", "private_key": "Private key"}
ATTRIBUTE_LABELS = {"url": "Address", "username": "Username", "hosts": "Hosts", "principals": "Accounts it may certify",
                    "project": "Project", "public_key": "Public key"}
KIND_ATTRIBUTES = {"login": ("url", "username"), "value": ("url", "username"), "ssh-key": ("username", "hosts"),
                   "ssh-ca": ("principals", "hosts")}
USE_LABELS = {"read": "Reveals its value to the agent", "sign": "Connects without revealing the key",
              "certify": "Issues short-lived certificates without revealing the key"}

# The only script on these pages. Its hash goes into the page's policy.
COPY_SCRIPT = """document.querySelectorAll("button[data-copy]").forEach(button => button.addEventListener("click", async () => {
  try { await navigator.clipboard.writeText(document.getElementById(button.dataset.copy).textContent); button.textContent = "Copied"; }
  catch { button.textContent = "Select the text to copy it"; }
}));"""
SCRIPT_SOURCE = "'sha256-" + base64.b64encode(hashlib.sha256(COPY_SCRIPT.encode()).digest()).decode() + "'"

SECRETS_STYLE = """
.secret-hero{display:flex;align-items:center;gap:16px;padding:22px 24px}
.secret-hero h1{margin:0;overflow-wrap:anywhere}
.secret-hero .action-icon{width:46px;height:46px;border-radius:12px}
.secret-workspace{container:secret-workspace / inline-size}
.secret-workspace .notice{margin:0 0 12px}
.secret-actions,.secret-toolbar,.secret-tabs{display:flex;align-items:center;flex-wrap:wrap;gap:8px}
.secret-toolbar{justify-content:space-between;margin:0 0 18px}
.secret-actions form,.secret-row form{margin:0}
.secret-actions button,.secret-row button,.secret-search button{margin:0;min-height:44px}
.secret-control,.secret-primary{display:inline-flex;align-items:center;justify-content:center;gap:8px;min-height:44px;
  margin:0;padding:8px 13px;border:1px solid var(--divider,#c9d6dc);border-radius:8px;
  background:var(--panel,#fff);color:var(--text,#172a3a);font:inherit;font-weight:650;text-decoration:none}
.secret-control:hover,.secret-control:focus-visible{background:var(--accent-soft,#d8f0f4);color:var(--text,#172a3a)}
.secret-primary{background:var(--accent,#17657d);border-color:var(--accent,#17657d);color:var(--bg,#fff)}
.secret-primary:hover,.secret-primary:focus-visible{background:var(--text,#172a3a);color:var(--panel,#fff)}
.secret-control svg,.secret-primary svg{width:17px;height:17px;flex:none}
.secret-tabs{gap:6px;padding:0;margin:0;min-width:0}
.secret-tabs a{display:inline-flex;align-items:center;min-height:44px;padding:6px 11px;border-radius:8px;
  color:var(--muted,#49616e);font-weight:600;text-decoration:none}
.secret-tabs a:hover,.secret-tabs a[aria-current]{background:var(--accent-soft,#d8f0f4);color:var(--accent,#17657d)}
.secret-catalog,.secret-panel{border:1px solid var(--divider,#c9d6dc);border-radius:12px;background:var(--panel,#fff)}
.secret-search{display:flex;flex-wrap:wrap;align-items:center;gap:8px;padding:12px 16px;border-block:1px solid var(--divider,#c9d6dc)}
.secret-catalog>.secret-tabs{padding:8px 12px}
.secret-search input{flex:1 1 13rem;width:auto}
.secret-search input::placeholder{color:var(--muted,#49616e);opacity:1}
.secret-search select{flex:0 1 12rem;width:auto;max-width:100%}
.secret-fields input:not([type=checkbox]):not([type=radio]),.secret-fields select,.secret-fields textarea,
.secret-search input,.secret-search select{box-sizing:border-box;min-width:0;min-height:44px;padding:8px 11px;
  border:1px solid var(--line,#738995);border-radius:8px;background:var(--bg,#f3f8fa);color:inherit;font:inherit;font-weight:400}
.secret-fields select option,.secret-search select option{color:CanvasText;background:Canvas}
.secret-fields input[type=file]{max-width:100%}
.secret-fields textarea{min-height:6rem;font-family:monospace;resize:vertical}
.secret-columns,.secret-record{display:grid;grid-template-columns:minmax(0,1fr) minmax(5rem,.22fr) minmax(7rem,.31fr) 7rem;
  gap:12px;align-items:center;padding-inline:16px}
.secret-columns{padding-block:9px;background:var(--bg,#f3f8fa);color:var(--muted,#49616e);font-size:.8rem;font-weight:650}
ul.secret-directory{margin:0;padding:0;border:0;border-radius:0;background:none;list-style:none}
.secret-directory li{padding:0;margin:0;border-top:1px solid var(--divider,#c9d6dc)}
.secret-directory .secret-record{padding:12px 16px}
.secret-record:focus-within{background:var(--accent-soft,#d8f0f4)}
.secret-record-name{display:grid;grid-template-columns:auto minmax(0,1fr);align-items:start;gap:11px;
  color:var(--text,#172a3a);text-decoration:none;border-radius:6px}
.secret-record-name:hover strong,.secret-record-name:focus-visible strong{text-decoration:underline;text-underline-offset:3px}
.secret-record-meta{display:contents}
.secret-record form{margin:0;justify-self:end}
.secret-record .secret-control{white-space:nowrap;font-size:.83rem}
.secret-record-name strong,.secret-record-name small,.secret-record-description{display:block;overflow-wrap:anywhere}
.secret-record-name strong{font-size:.94rem}
.secret-record-description{font-size:.85rem}
.secret-record-name small,.secret-when{font-size:.79rem;color:var(--muted,#49616e)}
.secret-when time{display:block}
.secret-level{justify-self:start;display:inline-flex;align-items:center;gap:6px;padding:3px 8px;border-radius:6px;
  background:var(--bg,#f3f8fa);color:var(--muted,#49616e);font-size:.78rem;font-weight:700}
.secret-level::before{content:"";width:6px;height:6px;border-radius:50%;background:currentColor}
.secret-level-open{background:var(--sea-soft,#e1f3ed);color:var(--sea,#206452)}
.secret-level-guarded{background:var(--workspace-soft,#eee7f7);color:var(--workspace,#694399)}
.secret-level-strict{background:var(--stone-soft,#f8eddf);color:var(--stone,#80501f)}
.secret-empty{padding:26px 16px;text-align:center}
.secret-empty p{margin:4px 0 12px;color:var(--muted,#49616e)}
.secret-workspace .approval-nav{margin:0;padding:10px 16px;border-top:1px solid var(--divider,#c9d6dc)}
.secret-panel{min-width:0;margin:0 0 14px;padding:16px}
.secret-panel h2{margin:0 0 10px;font-size:1rem}
.secret-panel h2+p{margin-top:0;color:var(--muted,#49616e)}
.secret-fields{display:grid;gap:14px;margin:0;max-width:40rem}
.secret-fields>label{display:grid;gap:5px;font-weight:600}
.secret-fields>label:not(.approval-option)>:is(input,select,textarea){width:100%}
.secret-fields small{font-size:.82rem;font-weight:400;color:var(--muted,#49616e)}
.secret-fields .approval-option{display:flex;align-items:baseline;font-weight:400}
.secret-fields fieldset{margin:0;padding:0;border:0;min-width:0}
.secret-fields fieldset legend{padding:0;margin-bottom:6px;font-weight:650}
.secret-fields fieldset .approval-option{margin:0 0 3px;border-radius:8px}
.secret-fields fieldset .approval-option:has(input:checked){background:var(--accent-soft,#d8f0f4)}
.secret-form{max-width:44rem}
.secret-form-submit{margin-top:14px}
.secret-back{display:inline-flex;align-items:center;gap:6px;min-height:44px;margin-bottom:8px;font-weight:600}
.secret-facts{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,12rem),1fr));gap:16px;margin:0;
  padding:0;border:0;background:none}
.secret-facts dt{margin:0 0 3px;font-size:.8rem;color:var(--muted,#49616e)}
.secret-facts dd{margin:0;overflow-wrap:anywhere}
.secret-fact-wide{grid-column:1/-1}
.secret-detail-actions{margin:0 0 14px}
ul.secret-list{padding:0;margin:0 0 8px;border:0;background:none}
.secret-row{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:10px;padding:10px 0;border-top:1px solid var(--divider,#c9d6dc)}
.secret-group summary{padding:8px 0;cursor:pointer}
.secret-group form{margin-block:10px}
.secret-value{user-select:all;max-height:none;margin-top:0}
.secret-visible-actions{gap:8px 14px;padding:12px 14px;border:1px solid var(--divider,#c9d6dc);
  border-radius:10px;background:var(--panel,#fff)}
.secret-visible-actions>span{color:var(--muted,#49616e);font-size:.86rem}
.secret-table{width:100%;border-collapse:collapse;font-size:.86rem}
.secret-table th,.secret-table td{text-align:left;vertical-align:top;padding:9px 10px;border-bottom:1px solid var(--divider,#c9d6dc)}
.secret-table th{background:var(--bg,#f3f8fa);color:var(--muted,#49616e);white-space:nowrap}
.secret-scroll{max-width:100%;overflow-x:auto}
ul.secret-activity{list-style:none;padding:0;margin:0;border:0;background:none}
.secret-activity li{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:4px 12px;padding:9px 0;margin:0;
  border-top:1px solid var(--divider,#c9d6dc);font-size:.85rem}
.secret-activity time,.secret-activity small{color:var(--muted,#49616e);font-size:.79rem}
.secret-activity small{grid-column:1/-1}
@container secret-workspace (width < 540px){
  .secret-columns{display:none}
  .secret-directory .secret-record{grid-template-columns:34px minmax(0,1fr) auto;gap:8px 10px;padding-inline:12px}
  .secret-record-name{grid-column:1/-1}
  .secret-record-meta{display:flex;flex-wrap:wrap;align-items:center;gap:4px 8px;grid-column:2}
  .secret-record .secret-when time{display:inline}
}
@media(max-width:480px){
  .secret-hero{gap:10px;padding:14px}
  .secret-hero .action-icon{width:38px;height:38px}
  .secret-toolbar{display:grid;grid-template-columns:repeat(6,minmax(0,1fr));gap:6px}
  .secret-toolbar .secret-actions{display:contents}
  .secret-toolbar :is(.secret-control,.secret-primary){grid-column:span 2;gap:5px;padding-inline:5px;font-size:.83rem}
  .secret-toolbar .secret-actions:last-child .secret-control{grid-column:span 3}
  .secret-toolbar svg{width:15px;height:15px}
  .secret-catalog>.secret-tabs{gap:3px;padding:6px}
  .secret-catalog>.secret-tabs a{padding-inline:5px;font-size:.81rem}
  .secret-search{padding:10px}
  .secret-search input{flex-basis:100%}
  .secret-search select{flex:1 1 8rem}
  .secret-panel{padding:13px}
  .secret-facts{grid-template-columns:repeat(2,minmax(0,1fr))}
  .secret-activity li{grid-template-columns:1fr}
}
"""


@dataclass
class Reply:
    """What to send: a page, a redirect or a file."""
    title: str = "Secrets"
    content: str = ""
    status: int = 200
    location: str = ""
    data: bytes | None = None
    filename: str = ""
    script: bool = False
    return_to: str = ""


def handles(path: str) -> bool:
    return path.partition("?")[0] == PREFIX or path.startswith(PREFIX + "/")


def body_limit(path: str) -> int:
    return MAX_IMPORT_FORM_BYTES if path == PREFIX + "/import" else MAX_FORM_BYTES


def parse_form(content_type: str, body: bytes) -> dict[str, bytes]:
    """Read a form's fields, each at most once. File names are ignored."""
    fields: list[tuple[str, bytes]] = []
    if content_type == "application/x-www-form-urlencoded":
        for name, values in parse_qs(body.decode("ascii"), keep_blank_values=True, strict_parsing=True, max_num_fields=40,
                                     encoding="latin-1").items():
            fields += [(name, value.encode("latin-1")) for value in values]
    else:
        match = re.fullmatch(r"multipart/form-data; ?boundary=([A-Za-z0-9'()+_,./:=?-]{1,70})", content_type)
        pieces = (b"\r\n" + body).split(b"\r\n--" + match[1].encode()) if match else []
        if not 2 <= len(pieces) <= 42 or pieces[0] or pieces[-1] not in {b"--", b"--\r\n"}:
            raise ValueError("Invalid form")
        for piece in pieces[1:-1]:
            head, separator, value = piece.partition(b"\r\n\r\n")
            name = re.search(rb'(?im)^content-disposition: form-data; name="([a-z_]{1,32})"', head)
            if not separator or not name:
                raise ValueError("Invalid form")
            fields.append((name[1].decode(), value))
    result = dict(fields)
    if len(result) != len(fields):
        raise ValueError("Invalid form")
    return result


class Pages:
    """Render and act on one request."""

    def __init__(self, server, path: str):
        self.server, self.username = server, server.auth["username"]
        self.path, _, self.query = path.partition("?")

    def call(self, name: str, arguments: dict | None = None) -> dict:
        return self.server.exchange({"action": "secrets", "call": name, "arguments": arguments or {}, "actor": self.username})

    # Forms

    def token(self, path: str) -> str:
        fields = ["secrets", path, self.username]
        return hmac.new(self.server.secret, canonical(fields).encode(), hashlib.sha256).hexdigest()

    def form(self, path: str, inner: str, *, multipart: bool = False) -> str:
        encoding = ' enctype="multipart/form-data"' if multipart else ""
        return (f'<form method="post" action="{path}"{encoding}><input type="hidden" name="csrf" value="{self.token(path)}">' + inner + '</form>')

    def button(self, path: str, label: str, fields: str = "", *, primary: bool = False) -> str:
        style = "secret-primary" if primary else "secret-control"
        return self.form(path, f'{fields}<button class="{style}">{escape(label)}</button>')

    # Routes

    def _identifier(self) -> tuple[str, str]:
        identifier, _, action = self.path.removeprefix(PREFIX + "/").partition("/")
        if not ID_PATTERN.fullmatch(identifier) or action and action not in ACTIONS:
            raise ValueError("Page not found")
        return identifier, action

    def get(self) -> Reply:
        if self.path == PREFIX:
            return self.listing()
        section = self.path.removeprefix(PREFIX + "/")
        if section in SECTIONS and section != "end":
            return getattr(self, "show_" + section)()
        identifier, action = self._identifier()
        if action == "edit":
            entry = self.call("entry", {"id": identifier})
            return self.entry_form(entry["kind"], stored_values(entry), entry=entry)
        if action:
            return Reply(location=f"{PREFIX}/{identifier}")
        return self.show_entry(identifier)

    def post(self, form: dict[str, bytes]) -> Reply:
        supplied = form.pop("csrf", b"")
        if self.query or not hmac.compare_digest(supplied, self.token(self.path).encode()):
            raise ValueError("Invalid form token")
        section = self.path.removeprefix(PREFIX + "/")
        if section in SECTIONS and section != "log":
            return getattr(self, "submit_" + section)(form)
        identifier, action = self._identifier()
        entry_path = f"{PREFIX}/{identifier}"
        if action == "reveal":
            listing_query = text(form, "listing_query") if "listing_query" in form else None
            return self.reveal(identifier, text(form, "download"), listing_query=listing_query)
        if action == "edit":
            return self.save_entry(form, identifier)
        if action == "delete":
            require_tick(form)
            self.call("purge", {"id": identifier})
            return Reply(location=PREFIX + "?view=archived")
        if action not in {"archive", "restore", "previous"}:
            raise ValueError("Page not found")
        self.call("restore" if action == "previous" else action, {"id": identifier, **({"previous": True} if action == "previous" else {})})
        return Reply(location=entry_path)

    # Listing

    def listing(self) -> Reply:
        query = {name: values[0] for name, values in parse_qs(self.query, max_num_fields=5).items()}
        view, group, words = query.get("view", ""), query.get("group"), query.get("q", "")[:200]
        offset = int(query["offset"]) if query.get("offset", "").isdigit() and len(query["offset"]) < 7 else 0
        overview = self.call("overview")
        found = self.call("list", {"query": words, "offset": offset, "archived": view == "archived",
                                   **({"group": group} if group is not None else {}), **({"agent": True} if view == "agents" else {})})
        kept = {key: value for key, value in (("q", words), ("group", group), ("view", view)) if value}
        filters = {key: value for key, value in kept.items() if key != "view"}
        content = '<div class="secret-workspace"><div class="secret-toolbar"><div class="secret-actions">'
        content += (f'<a class="secret-primary" href="{PREFIX}/new">Add a secret</a>'
                    f'<a class="secret-control" href="{PREFIX}/groups">{render_icon("data")}Groups</a>'
                    f'<a class="secret-control" href="{PREFIX}/log">{render_icon("jobs")}Use log</a></div>'
                    f'<div class="secret-actions"><a class="secret-control" href="{PREFIX}/import">{render_icon("import")}Import</a>'
                    f'<a class="secret-control" href="{PREFIX}/export">{render_icon("export")}Export</a></div></div>')
        if not kept:
            content += notices(overview) + self.live_access(overview["grants"])
        content += '<section class="secret-catalog" aria-label="Stored secrets"><nav class="secret-tabs" aria-label="Secret views">'
        for key, label, number in (("", "Active", overview["active"]), ("agents", "Saved by agents", overview["agent"]),
                                   ("archived", "Archived", overview["archived"])):
            parameters = {**filters, **({"view": key} if key else {})}
            href = PREFIX + ("?" + urlencode(parameters) if parameters else "")
            current = ' aria-current="page"' if key == view else ""
            content += f'<a href="{escape(href)}"{current}>{label} ({number})</a>'
        content += '</nav>'
        content += (f'<form class="secret-search" method="get" action="{PREFIX}">'
                    + (f'<input type="hidden" name="view" value="{escape(view)}">' if view else "")
                    + f'<input type="search" name="q" value="{escape(words)}" '
                    'aria-label="Search names and descriptions" placeholder="Search names and descriptions">')
        if overview["groups"] or group:
            groups = sorted(set(overview["groups"]) | ({group} if group else set()))
            content += '<select name="group" aria-label="Group"><option value="">All groups</option>'
            for name in groups:
                selected = " selected" if group == name else ""
                content += f'<option value="{escape(name)}"{selected}>{escape(name)}</option>'
            content += '</select>'
        content += '<button class="secret-control">Search</button></form>'
        if found["secrets"]:
            time_label = "Archived" if view == "archived" else "Last used"
            content += ('<div class="secret-columns" aria-hidden="true"><span>Secret</span><span>Level</span>'
                        f'<span>{time_label}</span></div><ul class="secret-directory">')
            listing_query = urlencode({**kept, **({"offset": offset} if offset else {})})
            content += ''.join(self.listing_item(row, listing_query) for row in found["secrets"]) + '</ul>'
        elif filters:
            reset = PREFIX + ("?" + urlencode({"view": view}) if view else "")
            content += ('<div class="secret-empty"><strong>No secrets match these filters</strong>'
                        f'<p><a href="{escape(reset)}">Clear filters</a></p></div>')
        else:
            label = {"archived": "No archived secrets", "agents": "No secrets saved by agents"}.get(view, "No active secrets")
            content += f'<div class="secret-empty"><strong>{label}</strong></div>'
        content += pager(offset, len(found["secrets"]), found["more"], kept)
        return Reply(content=content + '</section></div>')

    def listing_item(self, row: dict, listing_query: str) -> str:
        path = f'{PREFIX}/{row["id"]}/reveal'
        action = self.form(path, f'<input type="hidden" name="listing_query" value="{escape(listing_query)}">'
                           f'<button class="secret-control" aria-label="Show value for {escape(row["name"])}">Show value</button>')
        return entry_item(row, action)

    def live_access(self, grants: list[dict]) -> str:
        if not grants:
            return ""
        rows = ''.join(
            f'<li class="secret-row"><span><strong>{escape(row["holder"])}</strong><br>{escape(row["target"])} · '
            f'{count(row["secrets"], "secret")} · until {moment(row["expires"])}</span>'
            + self.button(PREFIX + "/end", "End access", f'<input type="hidden" name="id" value="{row["id"]}">') + '</li>' for row in grants)
        everything = (self.button(PREFIX + "/end", "End all access", '<input type="hidden" name="id" value="all">')
                      if len(grants) > 1 and self.path == PREFIX else "")
        return f'<section class="secret-panel"><h2>Access now</h2><ul class="approval-tasks secret-list">{rows}</ul>{everything}</section>'

    def submit_end(self, form: dict[str, bytes]) -> Reply:
        self.call("revoke", {"id": text(form, "id")})
        return Reply(location=PREFIX)

    # One entry

    def show_entry(self, identifier: str) -> Reply:
        entry = self.call("entry", {"id": identifier})
        path, archived = f"{PREFIX}/{identifier}", entry["archived"]
        content = BACK
        if archived:
            content += (f'<p class="notice">Archived {moment(archived["at"])} by {escape(archived["by"])}: {escape(archived["reason"])}. '
                        'Agents cannot use it.' + (' It is deleted 90 days after archiving.' if is_agent(entry) else '') + '</p>')
        if entry["copied"]:
            content += f'<p class="notice">This holds the same value as your secret {escape(entry["copied"])}.</p>'
        content += '<div class="secret-actions secret-detail-actions">' + self.button(path + "/reveal", "Show value", primary=True)
        if archived:
            content += self.button(path + "/restore", "Restore")
        else:
            content += f'<a class="secret-control" href="{path}/edit">Edit or replace</a>' + self.button(path + "/archive", "Archive")
        content += '</div>'
        attributes = {ATTRIBUTE_LABELS[key]: ", ".join(value) if isinstance(value, list) else value for key, value in entry["attributes"].items()}
        facts = {"Kind": KIND_LABELS[entry["kind"]], "Group": entry["group"], **attributes,
                 "Stored": ", ".join(FIELD_LABELS[name].lower() for name in entry["fields"]),
                 "Longest approval": period(entry["limit"]) if entry["limit"] else "",
                 "Saved by": entry["creator"], "Changed": moment(entry["changed"]), "Last used": moment(entry["used"]) if entry["used"] else "Never",
                 "Expires": moment(entry["expires"]) if entry["expires"] else "When the thread that saved it ends" if entry["session"] else ""}
        description = (f'<div class="secret-fact-wide"><dt>Description</dt><dd>{escape(entry["description"])}</dd></div>'
                       if entry["description"] else "")
        content += (f'<section class="secret-panel"><h2>Details</h2><dl class="secret-facts"><div class="secret-fact-wide"><dt>Level</dt>'
                    f'<dd>{level_badge(entry["level"])}</dd><dd>{LEVEL_SUMMARIES[entry["level"]]}</dd></div>'
                    + description
                    + ''.join(f'<div><dt>{label}</dt><dd>{escape(value)}</dd></div>' for label, value in facts.items() if value)
                    + '</dl></section>')
        content += self.live_access([{**row, "secrets": 1} for row in entry["grants"]])
        if entry["previous"] and not archived:
            content += ('<section class="secret-panel"><h2>Earlier value</h2><p>Replaced ' + moment(entry["previous"][0]["replaced"])
                        + '. Kept for 30 days.</p>' + self.button(path + "/previous", "Restore the earlier value") + '</section>')
        if archived:
            content += ('<section class="secret-panel"><h2>Delete permanently</h2><p>The account or token itself stays valid wherever it was issued.</p>'
                        + self.form(path + "/delete", tick("Delete this secret and its earlier values for good")
                                    + '<button class="secret-control">Delete</button>') + '</section>')
        content += '<section class="secret-panel"><h2>Recent activity</h2>' + log_entries(entry["log"], named=False) + '</section>'
        return Reply(entry["name"], content)

    def reveal(self, identifier: str, download: str, *, listing_query: str | None = None) -> Reply:
        """Show a value once and return to the view where it was opened."""
        path = f"{PREFIX}/{identifier}"
        return_to = path
        if listing_query is not None:
            limits = {"q": 200, "group": 64, "view": 8, "offset": 6}
            filters = {key: value[:limits[key]] for key, value in parse_qsl(listing_query, max_num_fields=4)
                       if key in limits}
            return_to = PREFIX + ("?" + urlencode(filters) if filters else "")
        entry = self.call("reveal", {"id": identifier})
        if download:
            if download not in entry["secret"]:
                raise SecretError("That field is not stored")
            return Reply(data=decode(entry["secret"][download]), filename=entry["name"].replace("/", "-"))
        content = (f'<div class="secret-actions secret-detail-actions secret-visible-actions">'
                   f'<a class="secret-primary" href="{escape(return_to)}">Hide</a>'
                   f'<span>Hides automatically after {period(REVEAL_SECONDS)}.</span></div>')
        for number, (name, value) in enumerate(entry["secret"].items()):
            shown = [(FIELD_LABELS[name], display(decode(value)))]
            if name == "totp":
                shown.insert(0, ("One-time code", current_code(decode(value))))
            for part, (label, data) in enumerate(shown):
                content += f'<section class="secret-panel"><h2>{label}</h2>'
                if data is None:
                    content += '<p>This is binary data. Download it instead.</p>'
                else:
                    content += (f'<pre class="secret-value" id="value-{number}-{part}">{escape(data)}</pre>'
                                f'<button class="secret-control" type="button" data-copy="value-{number}-{part}">Copy</button>')
                content += '</section>'
            if name in {"value", "private_key"}:
                content += self.button(path + "/reveal", "Download", f'<input type="hidden" name="download" value="{name}">')
        return Reply(entry["name"], content, script=True, return_to=return_to)

    # Adding and editing

    def show_new(self) -> Reply:
        kind = parse_qs(self.query).get("kind", ["login"])[0]
        if kind not in KINDS:
            raise ValueError("Page not found")
        return self.entry_form(kind, {"level": ""})

    def entry_form(self, kind: str, values: dict, *, entry: dict | None = None, error: str = "") -> Reply:
        groups = self.call("overview")["groups"]
        path = f'{PREFIX}/{entry["id"]}/edit' if entry else PREFIX + "/new"
        back = f'{PREFIX}/{entry["id"]}' if entry else PREFIX
        content = f'<a class="secret-back" href="{back}">← {"Back to secret" if entry else "All secrets"}</a>'
        if error:
            content += f'<p class="notice" role="alert">{escape(error)}. Enter any secret value again before saving.</p>'
        if entry is None:
            content += '<nav class="secret-tabs secret-detail-actions" aria-label="Secret type">' + ''.join(
                f'<a href="{PREFIX}/new?kind={key}"' + (' aria-current="page"' if key == kind else '') + f'>{label}</a>'
                for key, label in KIND_LABELS.items()) + '</nav>'
        elif is_agent(entry):
            content += '<p>Agents can change this one too. To make it yours, rename it so that it no longer starts with agent/.</p>'
        inner = f'<input type="hidden" name="kind" value="{kind}">' + (
            f'<input type="hidden" name="revision" value="{escape(values.get("revision") or entry["revision"])}">' if entry else "")
        inner += '<section class="secret-panel"><h2>Details</h2><div class="secret-fields">'
        inner += field("name", "Name", values, required=True, hint="Lowercase, such as example/registry-token. Agents see it.")
        inner += field("description", "Description", values, hint="What it is for. Agents see it, so leave the value out.")
        for name in KIND_ATTRIBUTES[kind]:
            inner += field(name, ATTRIBUTE_LABELS[name], values, hint="Separate several with commas." if name in {"hosts", "principals"} else "")
        inner += '</div></section><section class="secret-panel"><h2>Secret value</h2><div class="secret-fields">'
        inner += value_fields(kind, entry)
        inner += '</div></section><section class="secret-panel"><h2>Access and lifetime</h2><div class="secret-fields">'
        inner += select("group", "Group", [("", "None"), *((name, name) for name in groups)], values.get("group", ""),
                        hint="One approval can cover a whole group.")
        inner += level_choice(values.get("level", ""), starting=entry is None)
        inner += select("limit", "Longest approval", [("", "The level’s limit"), *((str(seconds), label) for seconds, label in GRANT_LIMITS)],
                        str(values.get("limit") or ""), keep=True)
        lifetimes = [("", "Never"), *((str(seconds), label) for seconds, label in LIFETIMES)]
        if entry and (entry["expires"] or entry["session"]):
            lifetimes.insert(0, ("keep", "Unchanged: " + (moment(entry["expires"]) if entry["expires"] else "when its thread ends")))
        inner += select("lifetime", "Archive it after", lifetimes, values.get("lifetime", ""), hint="An archived secret cannot be used, and can be restored.")
        inner += ('</div></section><div class="secret-actions"><button class="secret-primary">Save</button>'
                  f'<a class="secret-control" href="{back}">Cancel</a></div>')
        title = f'Edit {entry["name"]}' if entry else "Add a secret"
        return Reply(title, f'<div class="secret-form">{content}{self.form(path, inner, multipart=True)}</div>', status=409 if error else 200)

    def submit_new(self, form: dict[str, bytes]) -> Reply:
        return self.save_entry(form, None)

    def save_entry(self, form: dict[str, bytes], identifier: str | None) -> Reply:
        kind = text(form, "kind")
        if kind not in KINDS:
            raise ValueError("Invalid form")
        values = {name: text(form, name) for name in ("name", "description", "group", "level", "limit", "lifetime", "revision", *ATTRIBUTE_LABELS)}
        try:
            arguments = {"name": values["name"], "description": values["description"], "group": values["group"],
                         "limit": seconds_choice(values["limit"], LEVEL_LIMITS["guarded"]),
                         "attributes": {name: names(values[name]) if name in {"hosts", "principals"} else values[name]
                                        for name in KIND_ATTRIBUTES[kind]}, **submitted_secret(kind, form)}
            if values["level"]:
                arguments["level"] = values["level"]
            if values["lifetime"] != "keep":
                arguments["lifetime"] = seconds_choice(values["lifetime"], LIFETIMES[-1][0])
            if identifier:
                arguments.update(id=identifier, revision=int(values["revision"]))
                self.call("update", arguments)
            else:
                identifier = self.call("create", {**arguments, "kind": kind})["id"]
        except (PrivilegeRequestRejected, SecretError) as exc:
            entry = self.call("entry", {"id": identifier}) if identifier else None
            return self.entry_form(kind, values, entry=entry, error=str(exc))
        return Reply(location=f"{PREFIX}/{identifier}")

    # Groups

    def show_groups(self) -> Reply:
        content = BACK + '<p>An agent can ask for a whole group at once. That covers its guarded secrets, never its strict or private ones.</p>'
        save = '<button class="secret-primary" name="do" value="save">Save</button>'
        delete = '<button class="secret-control" name="do" value="delete">Delete group</button>'
        for name, group in self.call("overview")["groups"].items():
            hidden = f'<input type="hidden" name="name" value="{escape(name)}">'
            content += f'<details class="secret-group secret-panel"><summary><strong>{escape(name)}</strong> · {count(group["count"], "secret")}</summary>'
            content += self.form(PREFIX + "/groups", hidden + '<div class="secret-fields">' + group_fields(group) + '</div><div class="secret-actions">'
                                 + save + ("" if group["count"] else delete) + '</div>')
            content += f'<p><a href="{PREFIX}?group={escape(name)}">See its secrets</a></p></details>'
        content += '<section class="secret-panel"><h2>Add a group</h2>' + self.form(PREFIX + "/groups", '<div class="secret-fields">' + field(
            "name", "Name", {}, required=True, hint="Lowercase letters, digits and dashes, such as example-lab.") + group_fields({"level": "guarded"})
            + '</div><div class="secret-actions secret-form-submit"><button class="secret-primary" name="do" value="add">Add group</button></div>') + '</section>'
        return Reply("Secret groups", f'<div class="secret-form">{content}</div>')

    def submit_groups(self, form: dict[str, bytes]) -> Reply:
        action, name = text(form, "do"), text(form, "name")
        if action == "delete":
            self.call("delete-group", {"name": name})
        elif action in {"add", "save"}:
            self.call("group", {"name": name, "description": text(form, "description"), "level": text(form, "level"), "new": action == "add"})
        else:
            raise ValueError("Invalid form")
        return Reply(location=PREFIX + "/groups")

    # Import and export

    def show_import(self, error: str = "") -> Reply:
        groups = self.call("overview")["groups"]
        content = BACK + (f'<p class="notice" role="alert">{escape(error)}</p>' if error else "")
        content += ('<section class="secret-panel"><h2>Import source</h2><p>Use a backup, a password manager CSV, or <code>NAME=value</code> lines. '
                    'You can review the entries before saving.</p>')
        content += self.form(PREFIX + "/import", '<div class="secret-fields">'
                             '<label>File<input type="file" name="file"></label>'
                             + area("pasted", "Or paste it here")
                             + '<label>Passphrase<input type="password" name="passphrase" autocomplete="off"><small>For an encrypted backup.</small></label>'
                             + field("prefix", "Put before each name", {}, hint="Optional, such as example-lab.")
                             + select("group", "Group", [("", "As in the backup, or none"), *((name, name) for name in groups)], "")
                             + '</div><div class="secret-actions secret-form-submit"><button class="secret-primary">Preview import</button></div>',
                             multipart=True) + '</section>'
        return Reply("Import secrets", f'<div class="secret-form">{content}</div>', status=409 if error else 200)

    def submit_import(self, form: dict[str, bytes]) -> Reply:
        if "ticket" in form:
            return self.finish_import(form)
        try:
            data = form.get("file") or form.get("pasted", b"")
            entries, groups = parse(data, prefix=text(form, "prefix"), passphrase=form.get("passphrase", b"").decode())
            present = existing(self.call, [entry["name"] for entry in entries])
        except SecretError as exc:
            return self.show_import(str(exc))
        ticket = secrets.token_urlsafe(32)
        self.server.secret_import = {"ticket": ticket, "expires": time.monotonic() + IMPORT_SECONDS, "username": self.username,
                                     "entries": entries, "groups": groups, "group": text(form, "group")}
        def outcome(entry: dict) -> str:
            match = present.get(entry["name"])
            return "New" if match is None else "Already stored" if match["kind"] == entry["kind"] else "Name used by another kind"

        rows = ''.join(f'<tr><td>{escape(entry["name"])}</td><td>{KIND_LABELS[entry["kind"]]}</td>'
                       f'<td>{escape(entry["attributes"].get("username", ""))}</td><td>{outcome(entry)}</td></tr>' for entry in entries)
        replaceable = sum(outcome(entry) == "Already stored" for entry in entries)
        content = (f'<a class="secret-back" href="{PREFIX}/import">← Back to import</a><section class="secret-panel"><h2>Review entries</h2>'
                   f'<p>{count(len(entries), "secret")} found, {len(entries) - len(present)} new. '
                   'Secrets that are already stored stay as they are.</p>')
        content += ('<div class="secret-scroll"><table class="secret-table"><thead><tr><th>Name</th><th>Kind</th><th>Username</th><th>Result</th></tr></thead>'
                    f'<tbody>{rows}</tbody></table></div>')
        content += self.form(PREFIX + "/import", f'<input type="hidden" name="ticket" value="{ticket}">' + (
            '<label class="approval-option"><input type="checkbox" name="replace" value="1"> <span>Replace the value of '
            f'{count(replaceable, "stored secret")}. Earlier values stay restorable for 30 days.</span></label>' if replaceable else "")
            + '<div class="secret-actions secret-form-submit"><button class="secret-primary">Import</button></div>') + '</section>'
        return Reply("Confirm the import", content)

    def finish_import(self, form: dict[str, bytes]) -> Reply:
        saved, self.server.secret_import = self.server.secret_import, None
        if (saved is None or saved["expires"] <= time.monotonic() or saved["username"] != self.username
                or not hmac.compare_digest(form["ticket"], saved["ticket"].encode())):
            return self.show_import("That preview has expired. Choose the file again")
        result = add_all(self.call, saved["entries"], saved["groups"], group=saved["group"], replace=form.get("replace") == b"1", now=time.time())
        content = BACK + f'<p>Added {result["added"]}, replaced {result["replaced"]}, left {result["skipped"]} as they were.</p>'
        if result["problems"]:
            content += '<p class="notice">These were not saved:</p><ul>' + ''.join(f'<li>{escape(item)}</li>' for item in result["problems"]) + '</ul>'
        return Reply("Import finished", content)

    def show_export(self, error: str = "") -> Reply:
        overview = self.call("overview")
        groups = [("", f'Everything ({overview["active"]})'), *((name, f'{name} ({row["count"]})') for name, row in overview["groups"].items() if row["count"])]
        chooser = select("group", "Secrets", groups, "")
        content = BACK + (f'<p class="notice" role="alert">{escape(error)}</p>' if error else "")
        content += ('<section class="secret-panel"><h2>Encrypted backup</h2><p>Holds everything needed to restore on this or another machine. '
                    'It opens here or with <code>gpg --decrypt</code>. Nobody can recover a lost passphrase.</p>')
        content += self.form(PREFIX + "/export", '<div class="secret-fields">' + chooser + ''.join(
            f'<label>{label}<input type="password" name="{name}" minlength="12" required autocomplete="new-password"></label>'
            for name, label in (("passphrase", "Passphrase"), ("repeat", "Repeat passphrase")))
            + '</div><div class="secret-actions secret-form-submit"><button class="secret-primary" name="format" value="backup">Download backup</button></div>') + '</section>'
        content += '<section class="secret-panel"><h2>Password manager CSV</h2><p>Includes logins and values. Keys, one-time code seeds and binary values are left out.</p>'
        content += self.form(PREFIX + "/export", '<div class="secret-fields">' + chooser + '</div>'
                             + tick("The file is not encrypted. Anyone who opens it can read every value")
                             + '<button class="secret-control" name="format" value="csv">Download CSV</button>') + '</section>'
        return Reply("Export secrets", f'<div class="secret-form">{content}</div>', status=409 if error else 200)

    def submit_export(self, form: dict[str, bytes]) -> Reply:
        group = text(form, "group") or None
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d")
        try:
            if text(form, "format") == "csv":
                require_tick(form)
                return Reply(data=to_csv(collect(self.call, group)[0])[0], filename=f"secrets-{stamp}.csv")
            passphrase = form.get("passphrase", b"").decode()
            if passphrase != form.get("repeat", b"").decode():
                raise SecretError("The passphrases do not match")
            return Reply(data=encrypt(backup(*collect(self.call, group)), passphrase), filename=f"secrets-{stamp}.gpg")
        except SecretError as exc:
            return self.show_export(str(exc))

    # Use log

    def show_log(self) -> Reply:
        value = parse_qs(self.query).get("offset", ["0"])[0]
        offset = int(value) if value.isdigit() and len(value) < 7 else 0
        page = self.call("log", {"offset": offset})
        content = BACK + '<section class="secret-panel">' + log_entries(page["records"])
        content += pager(offset, len(page["records"]), page["more"], {}, PREFIX + "/log") + '</section>'
        return Reply("Secret use log", content)


BACK = f'<a class="secret-back" href="{PREFIX}">← All secrets</a>'


def escape(value: object) -> str:
    return html.escape(str(value), quote=True)


def text(form: dict[str, bytes], name: str) -> str:
    return form.get(name, b"").decode("utf-8").strip()


def names(value: str) -> list[str]:
    return [item for item in re.split(r"[\s,]+", value) if item]


def require_tick(form: dict[str, bytes]) -> None:
    if form.get("confirm") != b"1":
        raise SecretError("Tick the box to confirm first")


def seconds_choice(value: str, limit: int) -> int | None:
    if not value:
        return None
    if not value.isdigit() or not 0 < int(value) <= limit:
        raise ValueError("Invalid form")
    return int(value)


def moment(value: float) -> str:
    return datetime.fromtimestamp(value, timezone.utc).strftime("%d %b %Y, %H:%M UTC")


def tick(label: str) -> str:
    from common.service_tools.privilege_approval import confirmation

    return confirmation(label)


def display(value: bytes) -> str | None:
    try:
        return value.decode("utf-8")
    except UnicodeDecodeError:
        return None


def current_code(seed: bytes) -> str:
    try:
        return totp_code(seed.decode())
    except SecretError as exc:
        return str(exc)


def stored_values(entry: dict) -> dict:
    attributes = {key: ", ".join(value) if isinstance(value, list) else value for key, value in entry["attributes"].items()}
    lifetime = "keep" if entry["expires"] or entry["session"] else ""
    return {**attributes, **{key: entry[key] for key in ("name", "description", "group", "level", "limit", "revision")}, "lifetime": lifetime}


def submitted_secret(kind: str, form: dict[str, bytes]) -> dict:
    """Collect secret fields. An empty one keeps what is stored."""
    primary, secret = KINDS[kind][0], {}
    value = form.get("file") or normalized(form.get(primary, b""))
    if form.get("generate") == b"1":
        if value:
            raise SecretError("Enter a value or have one generated, not both")
    elif value:
        secret[primary] = encode(value)
    for name in KINDS[kind][1:]:
        if form.get("remove_" + name) == b"1":
            secret[name] = ""
        elif extra := normalized(form.get(name, b"")):
            secret[name] = encode(extra)
    return {**({"secret": secret} if secret else {}), **({"generate": True} if form.get("generate") == b"1" else {})}


def normalized(value: bytes) -> bytes:
    """Undo a browser's line endings. One line loses its ending."""
    value = value.replace(b"\r\n", b"\n")
    single = value.removesuffix(b"\n")
    return value if b"\n" in single else single


def field(name: str, label: str, values: dict, *, required: bool = False, hint: str = "") -> str:
    return (f'<label>{escape(label)}<input name="{name}" value="{escape(values.get(name) or "")}" autocomplete="off" autocapitalize="none" spellcheck="false"'
            + (" required" if required else "") + '>' + (f'<small>{escape(hint)}</small>' if hint else "") + '</label>')


def area(name: str, label: str, hint: str = "") -> str:
    # Spell checking could send a value to a browser vendor.
    return (f'<label>{escape(label)}<textarea name="{name}" autocomplete="off" autocapitalize="none" spellcheck="false"></textarea>'
            + (f'<small>{escape(hint)}</small>' if hint else "") + '</label>')


def select(name: str, label: str, options: list[tuple[str, str]], chosen: str, *, hint: str = "", keep: bool = False) -> str:
    if keep and chosen not in {value for value, _label in options}:
        options = [*options, (chosen, period(int(chosen)))]
    return (f'<label>{escape(label)}<select name="{name}">' + ''.join(
        f'<option value="{escape(value)}"' + (" selected" if value == chosen else "") + f'>{escape(caption)}</option>' for value, caption in options)
        + '</select>' + (f'<small>{escape(hint)}</small>' if hint else "") + '</label>')


def value_fields(kind: str, entry: dict | None) -> str:
    primary = KINDS[kind][0]
    keep = "Leave empty to keep the stored one." if entry else ""
    if primary == "password":
        content = f'<label>Password<input type="password" name="password" autocomplete="new-password"><small>{keep}</small></label>'
    else:
        content = area(primary, FIELD_LABELS[primary], keep) + '<label>Or choose a file<input type="file" name="file"></label>'
    content += ('<label class="approval-option"><input type="checkbox" name="generate" value="1"> <span>Generate '
                + ("an SSH key" if primary == "private_key" else "a random one") + '</span></label>')
    for name in KINDS[kind][1:]:
        stored = entry is not None and name in entry["fields"]
        hint = "Agents receive the current code, never this seed." if name == "totp" else "Agents receive these only with access to the value."
        content += (f'<label>{FIELD_LABELS[name]}<input type="password" name="{name}" autocomplete="off"><small>{hint}</small></label>'
                    if name == "totp" else area(name, FIELD_LABELS[name], hint))
        if stored:
            content += (f'<label class="approval-option"><input type="checkbox" name="remove_{name}" value="1"> '
                        f'<span>Remove the stored {FIELD_LABELS[name].lower()}</span></label>')
    return content


def level_choice(chosen: str, *, starting: bool = False) -> str:
    options = [("", "The group’s level, or guarded without a group")] if starting else []
    options += [(level, f"{level.capitalize()}. {LEVEL_SUMMARIES[level]}") for level in LEVELS]
    return '<fieldset><legend>Level</legend>' + ''.join(
        f'<label class="approval-option"><input type="radio" name="level" value="{value}"' + (" checked" if value == chosen else "")
        + f'> <span>{label}</span></label>' for value, label in options) + '</fieldset>'


def group_fields(group: dict) -> str:
    return (field("description", "Description", group, hint="Agents see it.") + select(
        "level", "Starting level for new secrets", [(level, level.capitalize()) for level in LEVELS], group["level"]))


def entry_item(row: dict, action: str) -> str:
    kind, level = row["kind"], row["level"]
    icon = {"login": "security", "ssh-ca": "certificate"}.get(kind, "access")
    details = " · ".join(filter(None, (KIND_LABELS[kind], row["group"], row["attributes"].get("username", ""))))
    archived = row.get("archived")
    at = archived["at"] if archived else row["used"]
    when = '<span>Never used</span>'
    if at:
        date = datetime.fromtimestamp(at, timezone.utc)
        label = "Archived" if archived else "Last used"
        when = f'<time datetime="{date.isoformat()}" aria-label="{label} {moment(at)}">{moment(at)}</time>'
    return (f'<li class="secret-record"><a class="secret-record-name" href="{PREFIX}/{row["id"]}">'
            f'<span class="action-icon tone-sea">{render_icon(icon)}</span><span><strong>{escape(row["name"])}</strong>'
            + (f'<span class="secret-record-description">{escape(row["description"])}</span>' if row["description"] else "")
            + f'<small>{escape(details)}</small></span></a><div class="secret-record-meta">{level_badge(level)}'
            f'<span class="secret-when">{when}</span></div>{action}</li>')


def level_badge(level: str) -> str:
    return f'<span class="secret-level secret-level-{level}">{escape(level.capitalize())}</span>'


def notices(overview: dict) -> str:
    messages = []
    if overview["disabled"]:
        messages.append("The broker policy refuses requests for access. Agents can still use open secrets.")
    if overview["unprotected"]:
        messages.append(f'New access is refused because {overview["unprotected"]}. An agent there could read every secret without asking. '
                        'Setup with --approval-panel or --harden-agent removes that path.')
    if overview["damaged"]:
        messages.append(f'{count(len(overview["damaged"]), "stored file")} could not be read. Restore from a backup.')
    if overview["expiring"]:
        messages.append("Expires within a week: " + ", ".join(overview["expiring"]) + ".")
    for copy, original in overview["copied"].items():
        messages.append(f"{copy} holds the same value as your secret {original}.")
    return ''.join(f'<p class="notice">{escape(message)}</p>' for message in messages)


def log_entries(records: list[dict], *, named: bool = True) -> str:
    if not records:
        return '<p>Nothing recorded yet.</p>'
    rows = ''
    for record in records:
        details = [f'{key.replace("_", " ")}: {", ".join(map(str, value)) if isinstance(value, list) else value}'
                   for key, value in record.items() if key not in {"at", "action", "name", "actor", "grant"} and value]
        action = escape(record["action"].capitalize())
        actor, when, detail = escape(record["actor"]), moment(record["at"]), escape("; ".join(details))
        if named:
            rows += (f'<tr><td>{when}</td><td>{action}</td><td>{escape(record["name"])}</td>'
                     f'<td>{actor}</td><td>{detail}</td></tr>')
        else:
            timestamp = datetime.fromtimestamp(record["at"], timezone.utc).isoformat()
            rows += (f'<li><span><strong>{action}</strong> · {actor}</span><time datetime="{timestamp}">{when}</time>'
                     + (f'<small>{detail}</small>' if detail else "") + '</li>')
    if not named:
        return f'<ul class="secret-activity">{rows}</ul>'
    return ('<div class="secret-scroll"><table class="secret-table"><thead><tr><th>When</th><th>What</th>'
            f'<th>Secret</th><th>Who</th><th>Details</th></tr></thead><tbody>{rows}</tbody></table></div>')


def pager(offset: int, shown: int, more: bool, parameters: dict, path: str = PREFIX) -> str:
    links = []
    if offset:
        links.append((parameters, "First page"))
    if more:
        links.append(({**parameters, "offset": offset + shown}, "Next page"))
    return '<p class="approval-nav">' + ' '.join(
        f'<a href="{escape(path + ("?" + urlencode(query) if query else ""))}">{label}</a>' for query, label in links) + '</p>' if links else ""


def render_secret_review(plan: dict, reason: str) -> str:
    """List every secret and use that an approval covers."""
    holder = plan["parameters"]["holder"]["label"]
    rows = ''.join(f'<tr><td>{escape(row["name"])}</td><td>{escape(row["detail"])}</td><td>{escape(row["level"].capitalize())}</td>'
                   f'<td>{escape(". ".join(USE_LABELS[use] for use in row["uses"]))}</td></tr>' for row in plan["secrets"])
    content = f'<p><strong>{escape(holder)}</strong> gave this reason, which nothing has checked:<br>{escape(reason)}</p>'
    content += (f'<div class="secret-scroll"><table class="secret-table"><thead><tr><th>Secret</th><th>For</th><th>Level</th><th>Use</th></tr></thead>'
                f'<tbody>{rows}</tbody></table></div>')
    if plan.get("omitted"):
        content += ('<p>1 strict secret in this group is not included and needs its own request.</p>' if plan["omitted"] == 1 else
                    f'<p>{plan["omitted"]} strict secrets in this group are not included and need their own requests.</p>')
    if plan["operation"] == "secret.grant":
        content += '<p>Ending access later does not undo what the agent did with it, and it can keep any value it read.</p>'
    return content


def render_secret_outcome(request: dict) -> str:
    if request["state"] == "failed":
        return f'<p class="notice">Nothing was granted: {escape((request.get("execution") or {}).get("failure") or "the broker refused it")}.</p>'
    if request["state"] == "succeeded":
        return f'<p>Done. <a href="{PREFIX}">See the secrets, who has access and how to end it</a>.</p>'
    if request["state"] == "invalidated":
        return '<p>One of these secrets changed after the request, so it no longer applies. The agent can ask again.</p>'
    return ""

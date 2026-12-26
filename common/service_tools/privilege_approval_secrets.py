"""The Secrets pages, served by the approval identity beside privilege reviews.

Pages show names and descriptions. A value appears only in the answer to a
reveal or an export, each of which the broker logs first. The pages' look is in
common.service_tools.privilege_secret_views.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import hmac
import re
import secrets
import time
from urllib.parse import parse_qs, parse_qsl, urlencode

from common.service_tools import privilege_secret_views as views
from common.service_tools.privilege_secret_views import PREFIX, address, escape, moment, when
from common.service_tools.privilege_secrets import OPERATIONS, OWNER_REASON, count, period
from lib.privilege_client import PrivilegeRequestRejected
from lib.privilege_policy import ID_PATTERN, canonical
from lib.secret_formats import MAX_IMPORT_BYTES, add_all, backup, collect, encrypt, existing, parse, to_csv
from lib.secret_store import KIND_LABELS, KINDS, LEVEL_LIMITS, LEVELS, SecretError, decode, encode, is_agent
from lib.secret_tools import totp_code, totp_period

MAX_FORM_BYTES = 128 * 1024
MAX_IMPORT_FORM_BYTES = MAX_IMPORT_BYTES + MAX_FORM_BYTES
IMPORT_SECONDS = 600
REVEAL_SECONDS = 120
ACTIONS = ("edit", "reveal", "archive", "restore", "previous", "delete")
SECTIONS = ("new", "import", "export", "groups", "log", "end")
# What a list address may hold, and how much of each.
FILTERS = {"q": 200, "group": 64, "level": 8, "view": 8, "offset": 6}
GRANT_LIMITS = ((900, "15 minutes"), (3600, "1 hour"), (8 * 3600, "8 hours"), (86400, "1 day"))
LIFETIMES = ((86400, "1 day"), (7 * 86400, "7 days"), (30 * 86400, "30 days"), (90 * 86400, "90 days"), (365 * 86400, "1 year"))
KIND_ATTRIBUTES = {"login": ("url", "username"), "value": ("url", "username"), "ssh-key": ("username", "hosts"),
                   "ssh-ca": ("principals", "hosts")}
# How the store's refusals start, for the field that each one is about.
FIELD_ERRORS = (("Use a name such as", "name"), ("A secret named", "name"), ("agent/ is where", "name"), ("Description must", "description"),
                ("The password is empty", "value"), ("The value is empty", "value"), ("The private key is empty", "value"),
                ("Enter a value or have one generated", "value"))


@dataclass
class Reply:
    """What to send: a page, a redirect or a file."""
    title: str = "Secrets"
    content: str = ""
    status: int = 200
    header: str = ""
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

    def asked(self, name: str) -> str:
        """One value from the address, or nothing."""
        return parse_qs(self.query, max_num_fields=6).get(name, [""])[0][:200]

    def offset(self) -> int:
        value = self.asked("offset")
        return int(value) if value.isascii() and value.isdigit() and len(value) < 7 else 0

    # Forms

    def token(self, path: str) -> str:
        fields = ["secrets", path, self.username]
        return hmac.new(self.server.secret, canonical(fields).encode(), hashlib.sha256).hexdigest()

    def form(self, path: str, inner: str, *, multipart: bool = False) -> str:
        encoding = ' enctype="multipart/form-data"' if multipart else ""
        return (f'<form method="post" action="{path}"{encoding}><input type="hidden" name="csrf" value="{self.token(path)}">' + inner + '</form>')

    def button(self, path: str, label: str, fields: str = "", *, style: str = "", icon: str = "") -> str:
        inner = views.icon_label(icon, label) if icon else escape(label)
        return self.form(path, f'{fields}<button class="secret-button {style}">{inner}</button>')

    def end_button(self, row: dict) -> str:
        return self.form(PREFIX + "/end", f'<input type="hidden" name="id" value="{row["id"]}"><button class="secret-button">End access'
                         f'<span class="secret-hidden"> for {escape(row["holder"])}</span></button>')

    def section(self, current: str, title: str, content: str, *, status: int = 200, overview: dict | None = None) -> Reply:
        """A page of the section itself, under the shared title and tabs."""
        return Reply(title, f'{views.tabs(current)}<div class="secret-page">{content}</div>', status=status, header=views.section_header(overview))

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
        view, group, level, words = (self.asked(name) for name in ("view", "group", "level", "q"))
        level, offset = level if level in LEVELS else "", self.offset()
        overview = self.call("overview")
        found = self.call("list", {"query": words, "offset": offset, "archived": view == "archived", "grouped": not words,
                                   **({"group": group} if group else {}), **({"level": level} if level else {}),
                                   **({"agent": True} if view == "agents" else {})})
        filters = {"q": words, "group": group, "level": level}
        narrowed = any(filters.values())
        content = ""
        if not narrowed and not view and not offset:
            content = views.waiting(self.waiting_requests()) + self.live_access(overview["grants"]) + views.notices(overview)
        rows = found["secrets"]
        if not rows and not narrowed and not offset:
            content += '<section class="secret-panel secret-catalog" aria-label="Stored secrets">' + (
                self.view_links(view, overview, filters) if view or overview["archived"] else "") + empty_view(view) + '</section>'
            return self.section("", "Secrets", content, overview=overview)
        content += ('<section class="secret-panel secret-catalog" aria-label="Stored secrets">' + self.view_links(view, overview, filters, search=True)
                    + (found_note(found["total"], view) if narrowed and rows else "")
                    + (self.catalog(rows, overview["groups"], {**filters, "view": view, "offset": offset or ""}, sections=not words) if rows else
                       '<div class="secret-empty"><h2>No secrets match</h2><p>Search looks at names, descriptions, usernames, addresses and hosts, '
                       f'never at values.</p><a class="secret-button" href="{address(view=view)}">Clear filters</a></div>')
                    + views.pager(offset, len(rows), found["total"], found["more"], {**filters, "view": view}) + '</section>')
        return self.section("", "Secrets", content, overview=overview)

    def view_links(self, view: str, overview: dict, filters: dict, *, search: bool = False) -> str:
        links = ''.join(
            f'<a href="{address(**filters, view=key)}"' + (' aria-current="page"' if key == view else "") + f'>{label} ({number})</a>'
            for key, label, number in (("", "All", overview["active"]), ("agents", "From agents", overview["agent"]),
                                       ("archived", "Archived", overview["archived"])))
        content = f'<div class="secret-filters"><nav class="secret-views" aria-label="Secret views">{links}</nav>'
        if search:
            groups = sorted(set(overview["groups"]) | ({filters["group"]} if filters["group"] else set()))
            content += (f'<form class="secret-search" method="get" action="{PREFIX}" role="search">'
                        + (f'<input type="hidden" name="view" value="{escape(view)}">' if view else "")
                        + f'<input type="search" name="q" value="{escape(filters["q"])}" maxlength="200" aria-label="Search secrets" placeholder="Search">'
                        + (views.select("group", "Group", [("", "Group"), *((name, name) for name in groups)], filters["group"], visible=False)
                           if groups else "")
                        + views.select("level", "Agent access", [("", "Access"), *((name, name.capitalize()) for name in LEVELS)],
                                       filters["level"], visible=False)
                        + '<button class="secret-button">Search</button></form>')
        return content + '</div>'

    def catalog(self, rows: list[dict], groups: dict, listing: dict, *, sections: bool) -> str:
        """The rows, under their groups unless a search ranked them."""
        query = urlencode({key: value for key, value in listing.items() if value})
        content = views.catalog_columns(listing["view"] == "archived")
        items = [(row, views.catalog_row(row, self.show_button(row, query))) for row in rows]
        if not sections or not any(row["group"] for row in rows):
            return content + '<ul class="secret-list">' + ''.join(item for _row, item in items) + '</ul>'
        heads: dict[str, list[str]] = {}
        for row, item in items:
            heads.setdefault(row["group"], []).append(item)
        for name, members in heads.items():
            title = f'<a href="{address(group=name)}">{escape(name)}</a>' if name else "Not in a group"
            note = groups.get(name, {}).get("description", "")
            content += (f'<section aria-label="{escape(name or "Not in a group")}"><div class="secret-group-head"><h2>{title}</h2>'
                        + (f'<span class="secret-note">{escape(note)}</span>' if note else "") + '</div><ul class="secret-list">' + ''.join(members) + '</ul></section>')
        return content

    def show_button(self, row: dict, listing_query: str) -> str:
        return self.form(f'{PREFIX}/{row["id"]}/reveal', f'<input type="hidden" name="listing_query" value="{escape(listing_query)}">'
                         f'<button class="secret-button is-quiet" aria-label="Show value for {escape(row["name"])}">{views.icon_label("reveal", "Show value")}</button>')

    def waiting_requests(self) -> list[dict]:
        """Read the requests that wait for the owner, with the reason each agent gave."""
        listed = self.server.exchange({"action": "list"})["requests"]
        return [self.server.exchange({"action": "status", "id": row["id"]})
                for row in listed if row["state"] == "pending" and row["operation"] in OPERATIONS][:8]

    def live_access(self, grants: list[dict]) -> str:
        if not grants:
            return ""
        everything = ('<footer>' + self.button(PREFIX + "/end", "End all access", '<input type="hidden" name="id" value="all">') + '</footer>'
                      if len(grants) > 1 else "")
        return ('<section class="secret-access" aria-labelledby="access-now"><h2 id="access-now">Access now</h2>'
                + views.access_rows(grants, self.end_button) + everything + '</section>')

    def submit_end(self, form: dict[str, bytes]) -> Reply:
        self.call("revoke", {"id": text(form, "id")})
        return Reply(location=PREFIX)

    # One entry

    def show_entry(self, identifier: str) -> Reply:
        entry = self.call("entry", {"id": identifier})
        show = self.button(f"{PREFIX}/{identifier}/reveal", "Show value", style="is-primary", icon="reveal")
        return self.entry_page(entry, show, views.masked_rows(entry))

    def entry_page(self, entry: dict, control: str, values: str, *, revealed: bool = False) -> Reply:
        """Everything about one secret. Only a reveal passes values in."""
        path, archived = f'{PREFIX}/{entry["id"]}', entry["archived"]
        content = ""
        if archived:
            content += (f'<div class="notice"><p><strong>Archived, so agents cannot use it.</strong> By {escape(archived["by"])}, {when(archived["at"])}'
                        + ("." if archived["reason"] == OWNER_REASON else f': “{escape(archived["reason"])}”.') + (' It is deleted 90 days after archiving.' if is_agent(entry) else '') + '</p></div>')
        if entry["copied"]:
            content += f'<div class="notice"><p>This holds the same value as your secret {escape(entry["copied"])}.</p></div>'
        seconds = f' style="--secret-seconds:{REVEAL_SECONDS}s"' if revealed else ""
        content += (f'<div class="secret-split"><section class="secret-panel"><div class="secret-panel-head{" secret-visible" if revealed else ""}"{seconds}>'
                    f'<h2>{KIND_LABELS[entry["kind"]]}</h2><div class="secret-actions">{control}</div></div>'
                    f'<dl class="secret-sheet">{views.attribute_rows(entry, copy=revealed)}{values}</dl></section>')
        content += f'<aside>{self.access_panel(entry)}{self.record_panel(entry, path)}</aside>'
        content += (f'<section class="secret-panel"><div class="secret-panel-head"><h2>Recent activity</h2><a href="{address("/log", name=entry["name"])}">Use log</a></div>'
                    + views.activity(entry["log"]) + '</section></div>')
        actions = "" if revealed else self.button(path + "/restore", "Restore") if archived else (
            f'<a class="secret-button" href="{path}/edit">Edit or replace</a>' + self.button(path + "/archive", "Archive"))
        page_header = views.header(views.shown_name(entry["name"]), lede=escape(entry["description"]), actions=actions, icon=views.KIND_ICONS[entry["kind"]])
        return Reply(entry["name"], f'<div class="secret-page">{content}</div>', header=page_header)

    def access_panel(self, entry: dict) -> str:
        """What stands between agents and this secret, and who is past it."""
        level, group = entry["level"], entry["group"]
        limit = min(entry["limit"] or LEVEL_LIMITS[level], LEVEL_LIMITS[level]) if level in LEVEL_LIMITS else 0
        inner = views.standing(level, archived=bool(entry["archived"])) + views.facts((
            ("Group", f'<a href="{address(group=group)}">{escape(group)}</a>' if group else ""),
            ("Longest access", period(limit) if limit else "")))
        content = f'<section class="secret-panel"><h2>Agent access</h2><div class="secret-body">{inner}</div></section>'
        if entry["grants"]:
            content += ('<section class="secret-access" aria-labelledby="access-now"><h2 id="access-now">Access now</h2>'
                        + views.access_rows(entry["grants"], self.end_button, one=True) + '</section>')
        return content

    def record_panel(self, entry: dict, path: str) -> str:
        content = '<section class="secret-panel"><h2>Record</h2><div class="secret-body">' + views.facts((
            ("Saved by", escape(entry["creator"])), ("Changed", when(entry["changed"])),
            ("Last used", when(entry["used"]) if entry["used"] else "Never"),
            ("Expires", when(entry["expires"]) if entry["expires"] else "When the thread that saved it ends" if entry["session"] else ""))) + '</div></section>'
        if entry["previous"] and not entry["archived"]:
            content += (f'<section class="secret-panel"><h2>Earlier value</h2><p>Replaced {when(entry["previous"][0]["replaced"])}. Kept for 30 days.</p>'
                        '<div class="secret-body">' + self.button(path + "/previous", "Restore the earlier value") + '</div></section>')
        if entry["archived"]:
            content += ('<section class="secret-panel"><h2>Delete permanently</h2><p>The account or token itself stays valid wherever it was issued.</p>'
                        '<div class="secret-body">' + self.form(path + "/delete", tick("Delete this secret and its earlier values for good")
                                                                + '<button class="secret-button is-danger">Delete</button>') + '</div></section>')
        return content

    def reveal(self, identifier: str, download: str, *, listing_query: str | None = None) -> Reply:
        """Show the values in place once, and return to the view where they were opened."""
        path = f"{PREFIX}/{identifier}"
        return_to = path
        if listing_query is not None:
            filters = {key: value[:FILTERS[key]] for key, value in parse_qsl(listing_query, max_num_fields=len(FILTERS)) if key in FILTERS}
            return_to = PREFIX + ("?" + urlencode(filters) if filters else "") + "#s-" + identifier
        # Read the description first, so nothing can fail once the log says the value was shown.
        entry = None if download else self.call("entry", {"id": identifier})
        revealed = self.call("reveal", {"id": identifier})
        if entry is None:
            if download not in revealed["secret"]:
                raise SecretError("That field is not stored")
            return Reply(data=decode(revealed["secret"][download]), filename=revealed["name"].replace("/", "-"))
        rows = ""
        for name, value in revealed["secret"].items():
            data = decode(value)
            if name == "totp":
                rows += current_codes(data)
                rows += views.sheet_row(views.FIELD_LABELS[name], f'<details><summary>Show the seed</summary><span class="secret-plain">{escape(data.decode())}</span></details>')
                continue
            keep = self.button(path + "/reveal", "Download", f'<input type="hidden" name="download" value="{name}">', style="is-quiet"
                               ) if name in {"value", "private_key"} else ""
            rows += views.value_row(name, data, keep)
        control = (f'<span class="secret-note" data-hide="{REVEAL_SECONDS}">Hides after {period(REVEAL_SECONDS)}</span>'
                   f'<a class="secret-button is-primary" href="{escape(return_to)}">Hide</a><span class="secret-hidden" role="status" data-copied></span>')
        reply = self.entry_page(entry, control, rows, revealed=True)
        reply.script, reply.return_to = True, return_to
        return reply

    # Adding and editing

    def show_new(self) -> Reply:
        kind = self.asked("kind") or "login"
        if kind not in KINDS:
            raise ValueError("Page not found")
        return self.entry_form(kind, {"level": "", "group": self.asked("group")})

    def entry_form(self, kind: str, values: dict, *, entry: dict | None = None, error: str = "") -> Reply:
        groups = self.call("overview")["groups"]
        path = f'{PREFIX}/{entry["id"]}/edit' if entry else PREFIX + "/new"
        back = f'{PREFIX}/{entry["id"]}' if entry else PREFIX
        where = next((name for start, name in FIELD_ERRORS if error.startswith(start)), "")
        about = lambda name: error if where == name else ""
        content = ""
        if error:
            content += ('<div class="notice" role="alert"><p><strong>Not saved.</strong> ' + ("" if where else f'{escape(error)}. ')
                        + 'Enter any secret value again before saving.</p></div>')
        if entry is None:
            content += views.kind_choice(kind)
        elif is_agent(entry):
            content += '<div class="notice"><p>Agents can change this one too. To make it yours, rename it so that it no longer starts with agent/.</p></div>'
        inner = f'<input type="hidden" name="kind" value="{kind}">' + (
            f'<input type="hidden" name="revision" value="{escape(values.get("revision") or entry["revision"])}">' if entry else "")
        inner += '<div class="secret-split is-form"><section class="secret-panel"><h2>What it is</h2><div class="secret-body secret-fields">'
        inner += views.name_field(values, agent=entry is not None and is_agent(entry), error=about("name"))
        inner += views.description_field(values, error=about("description")) + '<div class="secret-pair">'
        for name in KIND_ATTRIBUTES[kind]:
            inner += views.field(name, views.ATTRIBUTE_LABELS[name], values, hint="Separate several with commas." if name in {"hosts", "principals"} else "")
        inner += '</div></div></section><section class="secret-panel"><h2>Secret value</h2><div class="secret-body secret-fields">'
        inner += views.value_fields(kind, entry, error=about("value"))
        inner += '</div></section><aside><section class="secret-panel"><h2>Agent access</h2><div class="secret-body secret-fields">'
        inner += views.select("group", "Group", [("", "None"), *((name, name) for name in groups)], values.get("group", ""),
                              hint="One approval can cover the guarded secrets of a whole group.")
        inner += views.level_choice(values.get("level", ""), starting=entry is None)
        limit, lifetime = str(values.get("limit") or ""), values.get("lifetime", "")
        lifetimes = [("", "Never"), *((str(seconds), label) for seconds, label in LIFETIMES)]
        if entry and (entry["expires"] or entry["session"]):
            lifetimes.insert(0, ("keep", "Unchanged: " + (moment(entry["expires"]) if entry["expires"] else "when its thread ends")))
        inner += (f'<details{" open" if limit or lifetime else ""}><summary>Time limits</summary><div class="secret-fields">'
                  + views.select("limit", "Longest access", [("", "The level’s limit"), *((str(seconds), label) for seconds, label in GRANT_LIMITS)],
                                 limit, keep=True, hint="How long one approval can last.")
                  + views.select("lifetime", "Archive it after", lifetimes, lifetime, hint="An archived secret cannot be used, and can be restored.")
                  + '</div></details>')
        inner += ('</div></section></aside><div class="secret-actions"><button class="secret-button is-primary">Save</button>'
                  f'<a class="secret-button" href="{back}">Cancel</a></div></div>')
        title = f'Edit {entry["name"]}' if entry else "Add a secret"
        page_header = views.header(f'Edit {views.shown_name(entry["name"])}' if entry else title, icon=views.KIND_ICONS[kind])
        return Reply(title, f'<div class="secret-page">{content}{self.form(path, inner, multipart=True)}</div>',
                     status=409 if error else 200, header=page_header)

    def submit_new(self, form: dict[str, bytes]) -> Reply:
        return self.save_entry(form, None)

    def save_entry(self, form: dict[str, bytes], identifier: str | None) -> Reply:
        kind = text(form, "kind")
        if kind not in KINDS:
            raise ValueError("Invalid form")
        values = {name: text(form, name) for name in ("name", "description", "group", "level", "limit", "lifetime", "revision", *views.ATTRIBUTE_LABELS)}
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
        overview = self.call("overview")
        content = ""
        for name, group in overview["groups"].items():
            hidden = f'<input type="hidden" name="name" value="{escape(name)}">'
            buttons = '<button class="secret-button is-primary" name="do" value="save">Save</button>' + (
                "" if group["count"] else '<button class="secret-button is-danger" name="do" value="delete">Delete group</button>')
            content += (f'<li><div class="secret-group-row"><div><strong>{escape(name)}</strong>'
                        + (f'<p class="secret-note">{escape(group["description"])}</p>' if group["description"] else "") + '</div>'
                        f'<span class="secret-note">New secrets start {views.level_badge(group["level"])}</span><a href="{address(group=name)}">{count(group["count"], "secret")}</a></div>'
                        f'<details><summary>Edit<span class="secret-hidden"> {escape(name)}</span></summary>'
                        + self.form(PREFIX + "/groups", hidden + '<div class="secret-fields">' + group_fields(group) + f'<div class="secret-actions">{buttons}</div></div>')
                        + '</details></li>')
        listed = f'<ul class="secret-groups">{content}</ul>' if content else (
            '<div class="secret-empty"><h2>No groups yet</h2><p>Put secrets that belong to one job in a group, and an agent can ask for all of them at once.</p></div>')
        added = self.form(PREFIX + "/groups", '<div class="secret-fields">' + views.group_name_field({}) + group_fields({"level": "guarded"})
                          + '<div class="secret-actions"><button class="secret-button is-primary" name="do" value="add">Add group</button></div></div>')
        return self.section("/groups", "Secret groups", '<div class="secret-split"><section class="secret-panel" aria-label="Groups">' + listed + '</section>'
                            f'<aside><section class="secret-panel"><h2>Add a group</h2>{added}</section></aside>'
                            '<p class="secret-note">Approving a group covers its guarded secrets, never its strict or private ones.</p></div>', overview=overview)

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
        overview = self.call("overview")
        fields = ('<div class="secret-fields"><label>File<input type="file" name="file"><small>A backup from Export, a CSV file from a browser or password manager, '
                  'or <code>NAME=value</code> lines.</small></label>' + views.area("pasted", "Or paste it here")
                  + views.hidden_field("passphrase", "Passphrase", hint="Only for an encrypted backup.")
                  + '<div class="secret-pair">' + views.field("prefix", "Put before each name", {}, hint="Optional, such as example-lab.")
                  + views.select("group", "Group", [("", "As in the backup, or none"), *((name, name) for name in overview["groups"])], "")
                  + '</div><div class="secret-actions"><button class="secret-button is-primary">Preview import</button></div></div>')
        content = (views.alert(error) if error else "") + ('<div class="secret-form"><section class="secret-panel"><h2>Import secrets</h2>'
                   '<p class="secret-note">Nothing is saved until you have seen what would be added.</p>') + self.form(PREFIX + "/import", fields, multipart=True) + '</section></div>'
        return self.section("/import", "Import secrets", content, status=409 if error else 200, overview=overview)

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
            return "<strong>New</strong>" if match is None else "Already stored" if match["kind"] == entry["kind"] else "Name used by another kind"

        rows = ''.join(f'<tr><td>{views.shown_name(entry["name"])}</td><td>{KIND_LABELS[entry["kind"]]}</td>'
                       f'<td>{escape(entry["attributes"].get("username", ""))}</td><td>{outcome(entry)}</td></tr>' for entry in entries)
        replaceable, new = sum(outcome(entry) == "Already stored" for entry in entries), len(entries) - len(present)
        content = (f'<section class="secret-panel"><h2>Check before importing</h2><p>{count(len(entries), "secret")} found, {new} new. '
                   'Secrets that are already stored stay as they are.</p><div class="secret-scroll"><table class="secret-table is-paired"><thead><tr><th>Name</th><th>Kind</th>'
                   f'<th>Username</th><th>Result</th></tr></thead><tbody>{rows}</tbody></table></div>')
        replace = views.checkbox("replace", f'Replace the value of {count(replaceable, "stored secret")}. Earlier values stay restorable for 30 days.') if replaceable else ""
        content += self.form(PREFIX + "/import", f'<input type="hidden" name="ticket" value="{ticket}"><div class="secret-fields">{replace}'
                             + '<div class="secret-actions">' + ('<button class="secret-button is-primary">Import</button>' if new or replaceable else "")
                             + f'<a class="secret-button" href="{PREFIX}/import">Choose something else</a></div></div>') + '</section>'
        return self.section("/import", "Confirm the import", content)

    def finish_import(self, form: dict[str, bytes]) -> Reply:
        saved, self.server.secret_import = self.server.secret_import, None
        if (saved is None or saved["expires"] <= time.monotonic() or saved["username"] != self.username
                or not hmac.compare_digest(form["ticket"], saved["ticket"].encode())):
            return self.show_import("That preview has expired. Choose the file again")
        result = add_all(self.call, saved["entries"], saved["groups"], group=saved["group"], replace=form.get("replace") == b"1", now=time.time())
        problems = ''.join(f'<li>{escape(item)}</li>' for item in result["problems"])
        content = (f'<section class="secret-panel"><h2>Import finished</h2><div class="secret-body"><p role="status">Added {result["added"]}, replaced {result["replaced"]}, '
                   f'left {result["skipped"]} as they were.</p>' + (f'<div class="notice"><p>These were not saved:</p><ul>{problems}</ul></div>' if problems else "")
                   + f'<div class="secret-actions"><a class="secret-button is-primary" href="{PREFIX}">See your secrets</a></div></div></section>')
        return self.section("/import", "Import finished", content)

    def show_export(self, error: str = "") -> Reply:
        overview = self.call("overview")
        groups = [("", f'Everything ({overview["active"]})'), *((name, f'{name} ({row["count"]})') for name, row in overview["groups"].items() if row["count"])]
        chooser = views.select("group", "Secrets", groups, "")
        content = (views.alert(error) if error else "") + '<div class="secret-pair"><section class="secret-panel"><h2>Encrypted backup</h2>'
        content += ('<p>Holds everything needed to restore on this or another machine. It opens here or with <code>gpg --decrypt</code>. '
                    '<strong>Nobody can recover a lost passphrase.</strong></p>')
        content += self.form(PREFIX + "/export", '<div class="secret-fields">' + chooser + ''.join(
            views.hidden_field(name, label, hint=hint, complete="new-password", attributes=' minlength="12" required')
            for name, label, hint in (("passphrase", "Passphrase", "At least 12 characters."), ("repeat", "Repeat passphrase", "")))
            + '<div class="secret-actions"><button class="secret-button is-primary" name="format" value="backup">Download backup</button></div></div>') + '</section>'
        content += ('<section class="secret-panel"><h2>Password manager CSV</h2><p>Includes logins and values. Keys, one-time code seeds and binary values '
                    'are left out.</p>')
        content += self.form(PREFIX + "/export", '<div class="secret-fields">' + chooser
                             + tick("The file is not encrypted. Anyone who opens it can read every value")
                             + '<div class="secret-actions"><button class="secret-button" name="format" value="csv">Download CSV</button></div></div>') + '</section></div>'
        return self.section("/export", "Export secrets", content, status=409 if error else 200, overview=overview)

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
        offset, name = self.offset(), self.asked("name")
        page = self.call("log", {"offset": offset, **({"name": name} if name else {})})
        note = (f'Only <strong>{escape(name)}</strong>. <a href="{address(q=name)}">Find it</a> or <a href="{PREFIX}/log">show everything</a>.' if name else
                "Every use, change and decision, without any values.")
        content = (f'<section class="secret-panel"><div class="secret-panel-head"><p class="secret-note">{note}</p><p class="secret-note">Times are in UTC</p></div>'
                   + views.log_days(page["records"], named=not name) + views.pager(offset, len(page["records"]), None, page["more"], {"name": name}, "/log", size=40) + '</section>')
        return self.section("/log", "Secret use log", content)


def found_note(total: int, view: str) -> str:
    return f'<p class="secret-found"><span role="status">{count(total, "secret")} found</span><a href="{address(view=view)}">Clear filters</a></p>'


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


def tick(label: str) -> str:
    from common.service_tools.privilege_approval import confirmation

    return confirmation(label)


def current_codes(seed: bytes) -> str:
    """The code for now and those that follow it while the page stays open."""
    now = time.time()
    try:
        every = totp_period(seed.decode())
        codes = [totp_code(seed.decode(), now + every * number) for number in range(REVEAL_SECONDS // every + 2)]
    except SecretError as exc:
        return views.sheet_row("One-time code", escape(exc))
    return views.code_row(codes, every, every - now % every)


def empty_view(view: str) -> str:
    """Say why a list is empty and what to do next."""
    if view:
        title, note = {"archived": ("Nothing is archived", "Archived and expired secrets wait here. Agents cannot use them, and you can restore them.")}.get(
            view, ("Agents have not saved anything", "Agents keep the credentials they create here, under agent/, so that other threads can find them."))
        return f'<div class="secret-empty"><h2>{title}</h2><p>{note}</p></div>'
    return ('<div class="secret-empty"><h2>No secrets yet</h2><p>Keep logins, tokens and SSH keys here instead of in files or chats. Agents see what exists and '
            f'ask you before they use it.</p><div class="secret-actions"><a class="secret-button is-primary" href="{PREFIX}/new">Add a secret</a>'
            f'<a class="secret-button" href="{PREFIX}/import">Import from a password manager</a></div></div>')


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


def group_fields(group: dict) -> str:
    return views.description_field(group) + views.select("level", "Starting level for new secrets", [(level, level.capitalize()) for level in LEVELS], group["level"])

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
from urllib.parse import parse_qs, urlencode

from common.service_tools.privilege_secrets import count, period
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
.secret-fields{display:grid;gap:18px;max-width:40rem;margin:20px 0}.secret-fields>label,.secret-fields>div{display:grid;gap:6px;font-weight:600}
.secret-fields input:not([type=checkbox]):not([type=radio]),.secret-fields select,.secret-fields textarea,.secret-search input{font:inherit;font-weight:400;
width:100%;min-height:44px;padding:9px 12px;border:1px solid #8798a5;border-radius:8px;background:transparent;color:inherit}
.secret-fields select option{color:CanvasText;background:Canvas}.secret-fields textarea{min-height:7rem;font-family:monospace;resize:vertical}
.secret-fields small{font-weight:400;font-size:.85rem;opacity:.85}.secret-fields .approval-option{font-weight:400;display:flex}
.secret-search{display:flex;flex-wrap:wrap;gap:10px;margin:20px 0}.secret-search input{flex:1 1 14rem;width:auto}
.secret-links{display:flex;flex-wrap:wrap;gap:8px 18px}.secret-links a{display:inline-flex;align-items:center;min-height:44px}
.secret-links a[aria-current]{font-weight:700;text-decoration:none}ul.secret-list{padding:0;border:0;background:none}
.secret-row{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:12px;padding:12px 16px;border:1px solid #8798a5;border-radius:8px}.secret-row form{margin:0}
.secret-group summary{padding:12px 0;cursor:pointer}
.secret-value{user-select:all;max-height:none}.secret-actions{display:flex;flex-wrap:wrap;gap:12px;align-items:flex-start}
.secret-table{width:100%;border-collapse:collapse;font-size:.9rem}.secret-table th,.secret-table td{min-width:5.5rem;text-align:left;vertical-align:top;padding:9px 10px;border-bottom:1px solid #8798a5}
.secret-scroll{overflow-x:auto}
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

    def button(self, path: str, label: str, fields: str = "") -> str:
        return self.form(path, f'{fields}<button>{escape(label)}</button>')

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
            return self.reveal(identifier, text(form, "download"))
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
        filtered = bool(view or group is not None or words)
        content = "" if filtered else ('<p>Agents find secrets here by name and description. Each one’s level decides who may use its value.</p>'
                                       + notices(overview) + self.live_access(overview["grants"]))
        links = [(PREFIX + "/new", "Add a secret"), (PREFIX + "/import", "Import"), (PREFIX + "/export", "Export"),
                 (PREFIX + "/groups", "Groups"), (PREFIX + "/log", "Use log")]
        content += '<h2>Stored secrets</h2><p class="secret-links">' + ''.join(f'<a href="{href}">{label}</a>' for href, label in links) + '</p>'
        content += (f'<form class="secret-search" method="get" action="{PREFIX}"><input type="search" name="q" value="{escape(words)}" '
                    'aria-label="Search names and descriptions" placeholder="Search names and descriptions"><button>Search</button></form>')
        filters = [("All", overview["active"], {})]
        filters += [(name, row["count"], {"group": name}) for name, row in overview["groups"].items() if row["count"]]
        filters += [("Saved by agents", overview["agent"], {"view": "agents"}), ("Archived", overview["archived"], {"view": "archived"})]
        current = {key: value for key, value in (("view", view), ("group", group)) if value}
        content += '<p class="secret-links">' + ''.join(
            f'<a href="{escape(PREFIX + ("?" + urlencode(parameters) if parameters else ""))}"'
            + (' aria-current="true"' if parameters == current else '') + f'>{escape(label)} ({number})</a>'
            for label, number, parameters in filters if number or not parameters) + '</p>'
        content += '<ul class="approval-tasks secret-list">' + ''.join(entry_item(row) for row in found["secrets"]) + '</ul>' if found["secrets"] else (
            '<p>Nothing matches.</p>' if filtered else '<p>Nothing is stored yet.</p>')
        kept = {key: value for key, value in (("q", words), ("group", group), ("view", view)) if value}
        content += pager(offset, len(found["secrets"]), found["more"], kept)
        return Reply(content=content)

    def live_access(self, grants: list[dict]) -> str:
        if not grants:
            return ""
        rows = ''.join(
            f'<li class="secret-row"><span><strong>{escape(row["holder"])}</strong><br>{escape(row["target"])} · '
            f'{count(row["secrets"], "secret")} · until {moment(row["expires"])}</span>'
            + self.button(PREFIX + "/end", "End access", f'<input type="hidden" name="id" value="{row["id"]}">') + '</li>' for row in grants)
        everything = (self.button(PREFIX + "/end", "End all access", '<input type="hidden" name="id" value="all">')
                      if len(grants) > 1 and self.path == PREFIX else "")
        return f'<h2>Access now</h2><ul class="approval-tasks secret-list">{rows}</ul>{everything}'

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
        content += '<div class="secret-actions">' + self.button(path + "/reveal", "Show value")
        if archived:
            content += self.button(path + "/restore", "Restore")
        else:
            content += f'<p><a href="{path}/edit">Edit or replace</a></p>' + self.button(path + "/archive", "Archive")
        content += '</div>'
        attributes = {ATTRIBUTE_LABELS[key]: ", ".join(value) if isinstance(value, list) else value for key, value in entry["attributes"].items()}
        facts = {"Description": entry["description"], "Kind": KIND_LABELS[entry["kind"]],
                 "Level": f'{entry["level"].capitalize()}. {LEVEL_SUMMARIES[entry["level"]]}', "Group": entry["group"], **attributes,
                 "Stored": ", ".join(FIELD_LABELS[name].lower() for name in entry["fields"]),
                 "Longest approval": period(entry["limit"]) if entry["limit"] else "",
                 "Saved by": entry["creator"], "Changed": moment(entry["changed"]), "Last used": moment(entry["used"]) if entry["used"] else "Never",
                 "Expires": moment(entry["expires"]) if entry["expires"] else "When the thread that saved it ends" if entry["session"] else ""}
        content += '<dl>' + ''.join(f'<dt>{label}</dt><dd>{escape(value)}</dd>' for label, value in facts.items() if value) + '</dl>'
        content += self.live_access([{**row, "secrets": 1} for row in entry["grants"]])
        if entry["previous"] and not archived:
            content += '<h2>Earlier value</h2><p>Replaced ' + moment(entry["previous"][0]["replaced"]) + '. Kept for 30 days.</p>'
            content += self.button(path + "/previous", "Restore the earlier value")
        if archived:
            content += '<h2>Delete</h2><p>The account or token itself stays valid wherever it was issued.</p>'
            content += self.form(path + "/delete", tick("Delete this secret and its earlier values for good") + '<button>Delete</button>')
        content += '<h2>Recent activity</h2>' + log_table(entry["log"], named=False)
        return Reply(entry["name"], content)

    def reveal(self, identifier: str, download: str) -> Reply:
        """Show a value once. The page returns to the entry by itself."""
        entry = self.call("reveal", {"id": identifier})
        path = f"{PREFIX}/{identifier}"
        if download:
            if download not in entry["secret"]:
                raise SecretError("That field is not stored")
            return Reply(data=decode(entry["secret"][download]), filename=entry["name"].replace("/", "-"))
        content = f'<p><a href="{path}">Hide</a> · Hidden again after {period(REVEAL_SECONDS)}.</p>'
        for number, (name, value) in enumerate(entry["secret"].items()):
            shown = [(FIELD_LABELS[name], display(decode(value)))]
            if name == "totp":
                shown.insert(0, ("One-time code", current_code(decode(value))))
            for part, (label, data) in enumerate(shown):
                content += f'<h2>{label}</h2>'
                if data is None:
                    content += '<p>This is binary data. Download it instead.</p>'
                else:
                    content += (f'<pre class="secret-value" id="value-{number}-{part}">{escape(data)}</pre>'
                                f'<button type="button" data-copy="value-{number}-{part}">Copy</button>')
            if name in {"value", "private_key"}:
                content += self.button(path + "/reveal", "Download", f'<input type="hidden" name="download" value="{name}">')
        return Reply(entry["name"], content, script=True, return_to=path)

    # Adding and editing

    def show_new(self) -> Reply:
        kind = parse_qs(self.query).get("kind", ["login"])[0]
        if kind not in KINDS:
            raise ValueError("Page not found")
        return self.entry_form(kind, {"level": ""})

    def entry_form(self, kind: str, values: dict, *, entry: dict | None = None, error: str = "") -> Reply:
        groups = self.call("overview")["groups"]
        path = f'{PREFIX}/{entry["id"]}/edit' if entry else PREFIX + "/new"
        content = f'<p><a href="{PREFIX}{"/" + entry["id"] if entry else ""}">Cancel</a></p>'
        if error:
            content += f'<p class="notice" role="alert">{escape(error)}. Enter any secret value again before saving.</p>'
        if entry is None:
            content += '<p class="secret-links">' + ''.join(
                f'<a href="{PREFIX}/new?kind={key}"' + (' aria-current="true"' if key == kind else '') + f'>{label}</a>'
                for key, label in KIND_LABELS.items()) + '</p>'
        elif is_agent(entry):
            content += '<p>Agents can change this one too. To make it yours, rename it so that it no longer starts with agent/.</p>'
        inner = f'<input type="hidden" name="kind" value="{kind}">' + (
            f'<input type="hidden" name="revision" value="{escape(values.get("revision") or entry["revision"])}">' if entry else "")
        inner += '<div class="secret-fields">'
        inner += field("name", "Name", values, required=True, hint="Lowercase, such as example/registry-token. Agents see it.")
        inner += field("description", "Description", values, hint="What it is for. Agents see it, so leave the value out.")
        for name in KIND_ATTRIBUTES[kind]:
            inner += field(name, ATTRIBUTE_LABELS[name], values, hint="Separate several with commas." if name in {"hosts", "principals"} else "")
        inner += value_fields(kind, entry)
        inner += '</div><div class="secret-fields">'
        inner += select("group", "Group", [("", "None"), *((name, name) for name in groups)], values.get("group", ""),
                        hint="One approval can cover a whole group.")
        inner += level_choice(values.get("level", ""), starting=entry is None)
        inner += select("limit", "Longest approval", [("", "The level’s limit"), *((str(seconds), label) for seconds, label in GRANT_LIMITS)],
                        str(values.get("limit") or ""), keep=True)
        lifetimes = [("", "Never"), *((str(seconds), label) for seconds, label in LIFETIMES)]
        if entry and (entry["expires"] or entry["session"]):
            lifetimes.insert(0, ("keep", "Unchanged: " + (moment(entry["expires"]) if entry["expires"] else "when its thread ends")))
        inner += select("lifetime", "Archive it after", lifetimes, values.get("lifetime", ""), hint="An archived secret cannot be used, and can be restored.")
        inner += '</div><button>Save</button>'
        title = f'Edit {entry["name"]}' if entry else "Add a secret"
        return Reply(title, content + self.form(path, inner, multipart=True), status=409 if error else 200)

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
        save, delete = '<button name="do" value="save">Save</button>', '<button name="do" value="delete">Delete group</button>'
        for name, group in self.call("overview")["groups"].items():
            hidden = f'<input type="hidden" name="name" value="{escape(name)}">'
            content += f'<details class="secret-group"><summary><strong>{escape(name)}</strong> · {count(group["count"], "secret")}</summary>'
            content += self.form(PREFIX + "/groups", hidden + '<div class="secret-fields">' + group_fields(group) + '</div><div class="secret-actions">'
                                 + save + ("" if group["count"] else delete) + '</div>')
            content += f'<p><a href="{PREFIX}?group={escape(name)}">See its secrets</a></p></details>'
        content += '<h2>Add a group</h2>' + self.form(PREFIX + "/groups", '<div class="secret-fields">' + field(
            "name", "Name", {}, required=True, hint="Lowercase letters, digits and dashes, such as example-lab.") + group_fields({"level": "guarded"})
            + '</div><button name="do" value="add">Add</button>')
        return Reply("Secret groups", content)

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
        content += ('<p>Choose a backup from this page, a CSV file from a browser or password manager, or NAME=value lines. '
                    'Nothing is saved until you confirm the next page. Delete an unencrypted file afterwards.</p>')
        content += self.form(PREFIX + "/import", '<div class="secret-fields">'
                             '<label>File<input type="file" name="file"></label>'
                             + area("pasted", "Or paste it here")
                             + '<label>Passphrase<input type="password" name="passphrase" autocomplete="off"><small>For an encrypted backup.</small></label>'
                             + field("prefix", "Put before each name", {}, hint="Optional, such as example-lab.")
                             + select("group", "Group", [("", "As in the backup, or none"), *((name, name) for name in groups)], "")
                             + '</div><button>Preview</button>', multipart=True)
        return Reply("Import secrets", content, status=409 if error else 200)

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
        content = (f'<p><a href="{PREFIX}/import">Cancel</a></p><p>{count(len(entries), "secret")} found, {len(entries) - len(present)} new. '
                   'Secrets that are already stored stay as they are.</p>')
        content += self.form(PREFIX + "/import", f'<input type="hidden" name="ticket" value="{ticket}">' + (
            '<label class="approval-option"><input type="checkbox" name="replace" value="1"> <span>Replace the value of '
            f'{count(replaceable, "stored secret")}. Earlier values stay restorable for 30 days.</span></label>' if replaceable else "")
            + '<button>Import</button>')
        content += ('<div class="secret-scroll"><table class="secret-table"><thead><tr><th>Name</th><th>Kind</th><th>Username</th><th>Result</th></tr></thead>'
                    f'<tbody>{rows}</tbody></table></div>')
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
        content += ('<h2>Encrypted backup</h2><p>Holds everything needed to restore on this or another machine. '
                    'It opens here or with <code>gpg --decrypt</code>. Nobody can recover a lost passphrase.</p>')
        content += self.form(PREFIX + "/export", '<div class="secret-fields">' + chooser + ''.join(
            f'<label>{label}<input type="password" name="{name}" minlength="12" required autocomplete="new-password"></label>'
            for name, label in (("passphrase", "Passphrase"), ("repeat", "Repeat passphrase"))) + '</div><button name="format" value="backup">Download backup</button>')
        content += '<h2>CSV for a password manager</h2><p>Holds logins and values. Keys, one-time code seeds and binary values are left out.</p>'
        content += self.form(PREFIX + "/export", '<div class="secret-fields">' + chooser + '</div>'
                             + tick("The file is not encrypted. Anyone who opens it can read every value")
                             + '<button name="format" value="csv">Download CSV</button>')
        return Reply("Export secrets", content, status=409 if error else 200)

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
        return Reply("Secret use log", BACK + log_table(page["records"]) + pager(offset, len(page["records"]), page["more"], {}, PREFIX + "/log"))


BACK = f'<p><a href="{PREFIX}">All secrets</a></p>'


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


def entry_item(row: dict) -> str:
    facts = [KIND_LABELS[row["kind"]], row["level"].capitalize(), row["group"], row["attributes"].get("username", ""),
             f'archived {moment(row["archived"]["at"])}' if row.get("archived") else f'used {moment(row["used"])}' if row["used"] else "never used"]
    return (f'<li><a class="approval-task" href="{PREFIX}/{row["id"]}"><strong>{escape(row["name"])}</strong>'
            + (f'<span>{escape(row["description"])}</span>' if row["description"] else "")
            + f'<span class="muted">{escape(" · ".join(filter(None, facts)))}</span></a></li>')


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
        messages.append("Archived within a week: " + ", ".join(overview["expiring"]) + ".")
    for copy, original in overview["copied"].items():
        messages.append(f"{copy} holds the same value as your secret {original}.")
    return ''.join(f'<p class="notice">{escape(message)}</p>' for message in messages)


def log_table(records: list[dict], *, named: bool = True) -> str:
    if not records:
        return '<p>Nothing recorded yet.</p>'
    rows = ''
    for record in records:
        details = [f'{key.replace("_", " ")}: {", ".join(map(str, value)) if isinstance(value, list) else value}'
                   for key, value in record.items() if key not in {"at", "action", "name", "actor", "grant"} and value]
        rows += (f'<tr><td>{moment(record["at"])}</td><td>{escape(record["action"].capitalize())}</td>'
                 + (f'<td>{escape(record["name"])}</td>' if named else "") + f'<td>{escape(record["actor"])}</td><td>{escape("; ".join(details))}</td></tr>')
    return ('<div class="secret-scroll"><table class="secret-table"><thead><tr><th>When</th><th>What</th>' + ("<th>Secret</th>" if named else "")
            + f'<th>Who</th><th>Details</th></tr></thead><tbody>{rows}</tbody></table></div>')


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

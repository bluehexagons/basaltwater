"""Tests for the Secrets pages, from HTTP through a real broker object."""

from __future__ import annotations

import http.client
import os
import re
import shutil
import threading
import unittest
from urllib.parse import urlencode
from unittest.mock import patch

from common.service_tools.privilege_approval import ApprovalServer, approval_page, render_request
from common.service_tools.privilege_approval_secrets import MAX_FORM_BYTES, REVEAL_SECONDS, body_limit, handles, parse_form
from common.service_tools.privilege_secret_views import SCRIPT, SCRIPT_SOURCE, activity, browser_pattern, event, level_mark, when
from common.service_tools.privilege_broker import BrokerRequestRejected
from common.service_tools.web_panel_features import discover_features
from common.service_tools.web_panel_templates import panel_navigation
from lib.privilege_client import PrivilegeRequestRejected
from lib.privilege_policy import canonical
from lib.secret_formats import parse
from lib.secret_store import GROUP_PATTERN, LEVELS, NAME_PATTERN, decode, encode
from lib.secret_tools import totp_code
from tests.test_privilege_secrets import SecretCase

ORIGIN = "https://vm.example:9443"


class PageCase(SecretCase):
    def setUp(self):
        super().setUp()
        self.messages = []
        self.server = ApprovalServer(("127.0.0.1", 0), {"username": "owner"}, ORIGIN, self.exchange, integrated=True)
        # Identify the proxy without the Unix socket that only Nginx can use.
        self.server.integrated = False
        self.server.auth = {"username": "owner"}
        handler = type("Handler", (self.server.RequestHandlerClass,), {"authorized": self.authorize})
        self.server.RequestHandlerClass = handler
        thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()

        def close():
            self.server.shutdown()
            self.server.server_close()
            thread.join()

        self.addCleanup(close)

    @staticmethod
    def authorize(handler) -> bool:
        handler.approval_origin = handler.server.origin
        return True

    def exchange(self, message):
        self.messages.append(message)
        try:
            return self.broker.dispatch(message, 990, approval=True)
        except BrokerRequestRejected as exc:
            raise PrivilegeRequestRejected(str(exc)) from exc

    def fetch(self, path, *, body=None, content_type="application/x-www-form-urlencoded", origin=ORIGIN) -> tuple[int, dict, bytes]:
        connection = http.client.HTTPConnection(*self.server.server_address, timeout=10)
        try:
            headers = {"Host": "vm.example:9443", **({"Origin": origin, "Content-Type": content_type} if body is not None else {})}
            connection.request("GET" if body is None else "POST", path, body, headers)
            response = connection.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            connection.close()

    def get(self, path, status=200) -> str:
        code, _headers, body = self.fetch(path)
        self.assertEqual(code, status, body[-600:])
        return body.decode()

    def token(self, page, action) -> str:
        return re.search(rf'action="{re.escape(action)}"[^>]*><input type="hidden" name="csrf" value="([0-9a-f]+)"', self.get(page))[1]

    def submit(self, page, action, fields=None, *, status=303, multipart=False, origin=ORIGIN) -> tuple[dict, str | bytes]:
        fields = {"csrf": self.token(page, action), **(fields or {})}
        if multipart:
            boundary = "----exampleBoundary7"
            parts = b"".join(b"--" + boundary.encode() + b'\r\nContent-Disposition: form-data; name="' + name.encode() + b'"'
                             + (b'; filename="example"\r\nContent-Type: application/octet-stream' if isinstance(value, bytes) else b"")
                             + b"\r\n\r\n" + (value if isinstance(value, bytes) else value.encode()) + b"\r\n" for name, value in fields.items())
            body, content_type = parts + b"--" + boundary.encode() + b"--\r\n", f"multipart/form-data; boundary={boundary}"
        else:
            body, content_type = urlencode(fields).encode(), "application/x-www-form-urlencoded"
        code, headers, data = self.fetch(action, body=body, content_type=content_type, origin=origin)
        self.assertEqual(code, status, data[-900:])
        return headers, data


class SecretPageTests(PageCase):
    def test_adding_showing_and_editing_a_login(self):
        fields = {"kind": "login", "name": "example/login", "description": "Example <b>app</b>", "url": "https://app.example",
                  "username": "admin", "password": "example-password", "totp": "GEZDGNBVGY3TQOJQ", "notes": "one\r\ntwo", "file": b"",
                  "level": "", "group": "", "limit": "3600", "lifetime": "86400"}
        headers, _data = self.submit("/secrets/new?kind=login", "/secrets/new", fields, multipart=True)
        path = headers["Location"]
        entry = self.store.named("example/login")
        self.assertEqual(path, "/secrets/" + entry["id"])
        self.assertEqual((entry["level"], entry["limit"], decode(entry["secret"]["notes"])), ("guarded", 3600, b"one\ntwo"))
        for page in ("/secrets", path, path + "/edit", "/secrets/log", "/secrets?q=app"):
            content = self.get(page)
            self.assertNotIn("example-password", content)
            self.assertNotIn("<b>app", content)
        self.assertIn("&lt;b&gt;app", self.get(path))
        headers, data = self.submit(path, path + "/reveal", status=200)
        page = data.decode()
        self.assertIn("example-password", page)
        # Every code for as long as the page stays open, with the current one shown.
        codes = re.search(r'id="value-code" data-codes="([0-9 ]+)" data-period="30" data-left="[0-9.]+">([0-9]{6})<', page)
        self.assertEqual((len(codes[1].split()), codes[1].split()[0]), (REVEAL_SECONDS // 30 + 2, codes[2]))
        self.assertIn(totp_code("GEZDGNBVGY3TQOJQ"), codes[1].split()[:2])
        for beside in (">admin</span>", 'href="https://app.example"', "Example &lt;b&gt;app", "Hidden"):
            self.assertEqual(beside in page, beside != "Hidden")
        self.assertIn(SCRIPT_SOURCE, headers["Content-Security-Policy"])
        self.assertEqual(page.count("<script"), 1)
        self.assertIn(f"<script>{SCRIPT}</script>", page)
        self.assertEqual((headers["Cache-Control"], headers["Refresh"]), ("no-store", f"120; url={path}"))
        edit = {"kind": "login", "revision": "1", "name": "example/renamed", "description": "", "url": "", "username": "admin", "password": "",
                "remove_notes": "1", "level": "strict", "group": "", "limit": "", "lifetime": "keep"}
        self.submit(path + "/edit", path + "/edit", edit, multipart=True)
        entry = self.store.named("example/renamed")
        self.assertEqual((entry["level"], sorted(entry["secret"]), entry["attributes"]), ("strict", ["password", "totp"], {"username": "admin"}))
        self.assertIsNotNone(entry["expires"])
        stale = self.submit(path + "/edit", path + "/edit", {**edit, "description": "Second try"}, status=409, multipart=True)[1].decode()
        self.assertIn("changed since you opened it", stale)
        self.assertIn('value="Second try"', stale)

    def test_uploads_keep_their_exact_bytes_and_download_again(self):
        value = b"\0\r\n--\xff\r\nexample\r\n"
        fields = {"kind": "value", "name": "example/file", "value": "", "file": value, "level": "open"}
        path = self.submit("/secrets/new?kind=value", "/secrets/new", fields, multipart=True)[0]["Location"]
        page = self.submit(path, path + "/reveal", status=200)[1].decode()
        self.assertIn("binary data", page)
        token = re.search(r'name="csrf" value="([0-9a-f]+)"><input type="hidden" name="download"', page)[1]
        _status, headers, data = self.fetch(path + "/reveal", body=urlencode({"csrf": token, "download": "value"}).encode())
        self.assertEqual(data, value)
        self.assertEqual(headers["Content-Disposition"], 'attachment; filename="example-file"')

    def test_generated_values_and_mistakes(self):
        both = {"kind": "value", "name": "example/x", "value": "typed-value", "generate": "1", "level": ""}
        page = self.submit("/secrets/new?kind=value", "/secrets/new", both, status=409)[1].decode()
        self.assertIn("not both", page)
        self.assertIn('value="example/x"', page)
        self.assertNotIn("typed-value", page)
        self.submit("/secrets/new?kind=value", "/secrets/new", {**both, "value": ""})
        self.assertEqual(len(decode(self.store.named("example/x")["secret"]["value"])), 32)

    def test_archive_restore_and_delete(self):
        path = "/secrets/" + self.add()
        self.submit(path, path + "/archive")
        self.assertIn("Archived (1)", self.get("/secrets"))
        page = self.submit(path, path + "/delete", status=409)[1].decode()
        self.assertIn("Tick the box", page)
        self.submit(path, path + "/restore")
        self.submit(path, path + "/archive")
        self.submit(path, path + "/delete", {"confirm": "1"})
        self.assertEqual(self.store.entries, {})
        self.assertIn("no longer exists", self.get(path, status=409))

    def test_groups_filters_and_live_access(self):
        self.submit("/secrets/groups", "/secrets/groups", {"name": "example-lab", "description": "Lab", "level": "guarded", "do": "add"})
        self.submit("/secrets/groups", "/secrets/groups", {"name": "example-lab", "description": "", "level": "open", "do": "add"}, status=409)
        self.add(group="example-lab")
        self.save()
        self.assertIn("agent/example/token", self.get("/secrets?view=agents"))
        self.assertNotIn("agent/example/token", self.get("/secrets?group=example-lab"))
        self.assertNotIn("Access now", self.get("/secrets"))
        self.grant("example-lab", target="group")
        self.assertIn("Access now", self.get("/secrets"))
        self.submit("/secrets", "/secrets/end", {"id": next(iter(self.broker.secrets.grants))})
        self.assertEqual(self.broker.secrets.grants, {})
        self.submit("/secrets/groups", "/secrets/groups", {"name": "example-lab", "do": "delete"}, status=409)

    def test_search_preserves_the_secret_view_and_group(self):
        self.own("group", name="example-lab", level="open")
        identifier = self.add("example/registry", group="example-lab")
        self.own("archive", id=identifier)
        page = self.get("/secrets?view=archived&group=example-lab&q=registry")
        self.assertIn('type="hidden" name="view" value="archived"', page)
        self.assertIn('<option value="example-lab" selected>', page)
        self.assertIn('name="q" value="registry"', page)
        self.assertIn(f'href="/secrets/{identifier}"', page)
        self.assertIn('href="/secrets?q=registry&amp;group=example-lab"', page)

    def test_show_value_from_list_returns_to_the_same_filters(self):
        self.own("group", name="example-lab", level="guarded")
        self.add("example/first-registry", group="example-lab")
        identifier = self.add("example/registry", group="example-lab", level="strict")
        path = f"/secrets/{identifier}/reveal"
        listing = "/secrets?q=registry&group=example-lab&offset=1"
        page = self.get(listing)
        self.assertIn('aria-label="Show value for example/registry"', page)
        self.assertIn('name="listing_query" value="q=registry&amp;group=example-lab&amp;offset=1"', page)
        self.assertNotIn("example-value", page)
        headers, body = self.submit(listing, path, {"listing_query": listing.partition("?")[2]}, status=200)
        self.assertIn(b"example-value", body)
        self.assertIn(f'href="/secrets?q=registry&amp;group=example-lab&amp;offset=1#s-{identifier}">Hide</a>'.encode(), body)
        self.assertEqual((headers["Cache-Control"], headers["Refresh"]), ("no-store", f"120; url={listing}#s-{identifier}"))
        self.assertEqual(self.own("log")["records"][0]["action"], "revealed")

    def test_requests_wait_at_the_top_of_the_list(self):
        self.assertNotIn("Waiting for you", self.get("/secrets"))
        self.own("group", name="example-lab", level="guarded")
        self.add("example/one", group="example-lab")
        request = self.ask("request", target="group", name="example-lab", reason="<i>Work</i>", seconds=7200)
        page = self.get("/secrets")
        for expected in ("Waiting for you", "claude (T3 thread one)", "<strong>example-lab</strong> (1 secret) for 2 hours", "&lt;i&gt;Work",
                         f'href="/requests/{request["id"]}"'):
            self.assertIn(expected, page)
        self.assertNotIn("Waiting for you", self.get("/secrets?group=example-lab"))
        self.decide(request)
        page = self.get("/secrets")
        self.assertNotIn("Waiting for you", page)
        self.assertIn("</strong> can use <strong>example-lab</strong>", page)

    def test_the_list_groups_secrets_and_filters_by_level(self):
        self.own("group", name="example-lab", description="Lab machines", level="guarded")
        self.save("agent/example/token")
        self.add("example/loose", level="open")
        self.add("example/member", group="example-lab")
        page = self.get("/secrets")
        order = [page.index(f'aria-label="{text}"') for text in ("example-lab", "Show value for example/member", "Not in a group",
                                                                  "Show value for example/loose", "Show value for agent/example/token")]
        self.assertEqual(order, sorted(order))
        self.assertIn("Lab machines", page)
        self.assertIn('Agents can use <a href="/secrets?level=open">2 of 3 secrets</a>', page)
        page = self.get("/secrets?level=open")
        self.assertIn("Show value for example/loose", page)
        self.assertNotIn("Show value for example/member", page)
        self.assertIn('<option value="open" selected>', page)
        self.assertIn("No secrets match", self.get("/secrets?level=private"))
        self.assertIn("Show value for example/member", self.get("/secrets?level=unknown"))
        self.store.entries.clear()
        self.assertIn("No secrets yet", self.get("/secrets"))

    def test_long_lists_keep_their_filters_across_pages(self):
        for number in range(30):
            self.add(f"example/token-{number:02}")
        first = self.get("/secrets?q=token")
        self.assertIn("1 to 25 of 30", first)
        self.assertIn('href="/secrets?q=token&amp;offset=25">Next</a>', first)
        last = self.get("/secrets?q=token&offset=25")
        self.assertIn("26 to 30 of 30", last)
        self.assertIn('href="/secrets?q=token">Previous</a>', last)

    def test_a_refused_change_explains_itself_beside_the_field(self):
        self.add("example/taken")
        fields = {"kind": "value", "name": "example/taken", "value": "typed-value", "level": ""}
        page = self.submit("/secrets/new?kind=value", "/secrets/new", fields, status=409)[1].decode()
        self.assertRegex(page, r'<input name="name" value="example/taken"[^>]* aria-invalid="true" autofocus><small id="hint-name">'
                               r'<span class="secret-error">A secret named example/taken already exists')
        self.assertIn("Enter any secret value again", page)
        page = self.submit("/secrets/new?kind=value", "/secrets/new", {**fields, "name": "example/new", "value": ""}, status=409)[1].decode()
        self.assertRegex(page, r'class="secret-error" role="alert">The value is empty')

    def test_only_the_owners_addresses_are_links(self):
        for name, linked in (("example/site", True), ("agent/example/site", False)):
            save = self.own if linked else self.ask
            save("create" if linked else "save", name=name, kind="value", secret={"value": encode("example-value")}, description="Example",
                 attributes={"url": "https://app.example"})
            page = self.get("/secrets/" + self.store.named(name)["id"])
            self.assertIn("https://app.example", page)
            self.assertEqual('href="https://app.example"' in page, linked)

    def test_the_use_log_can_follow_one_secret(self):
        self.add("example/one")
        self.add("example/two")
        self.assertIn("example/two</a>", self.get("/secrets/log"))
        page = self.get("/secrets/log?name=example/one")
        self.assertIn("<strong>owner</strong> added it", page)
        self.assertNotIn("example/two", page)

    def test_an_archived_secret_says_who_archived_it_and_why(self):
        self.add("example/old")
        identifier = self.store.named("example/old")["id"]
        self.own("archive", id=identifier)
        page = self.get("/secrets/" + identifier)
        self.assertRegex(page, r"By owner, <time[^>]*>just now</time>\.</p>")
        self.assertIn("Applies again if you restore this secret.", page)
        self.save("agent/example/old")
        self.ask("archive", names=["agent/example/old"], reason="No <b>longer</b> used")
        page = self.get("/secrets/" + next(key for key, entry in self.store.entries.items() if entry["name"] == "agent/example/old"))
        self.assertRegex(page, r"By claude[^<]*, <time[^>]*>just now</time>: “No &lt;b&gt;longer&lt;/b&gt; used”\.")

    def test_a_search_counts_what_it_found_and_can_be_cleared(self):
        self.add("example/one")
        self.add("example/two")
        self.assertNotIn("Clear filters", self.get("/secrets"))
        page = self.get("/secrets?q=one&view=")
        self.assertIn('<span role="status">1 secret found</span><a href="/secrets">Clear filters</a>', page)

    def test_import_previews_before_saving(self):
        self.add("example/a", "old")
        _headers, page = self.submit("/secrets/import", "/secrets/import", {"file": b"a=new\nb=imported-value\n", "pasted": "", "passphrase": "",
                                                                            "prefix": "example", "group": ""}, status=200, multipart=True)
        page = page.decode()
        self.assertIn("2 secrets found, 1 new", page)
        self.assertNotIn("imported-value", page)
        self.assertEqual(len(self.store.entries), 1)
        fields = {name: re.search(rf'name="{name}" value="([^"]+)"', page)[1] for name in ("csrf", "ticket")}
        status, _headers, done = self.fetch("/secrets/import", body=urlencode({**fields, "replace": "1"}).encode())
        self.assertEqual(status, 200)
        self.assertIn("Added 1, replaced 1, left 0", done.decode())
        self.assertEqual(decode(self.store.named("example/a")["secret"]["value"]), b"new")
        # A ticket works once, and the parsed values do not stay in memory.
        self.assertIsNone(self.server.secret_import)
        self.assertEqual(self.fetch("/secrets/import", body=urlencode(fields).encode())[0], 409)
        bad = self.submit("/secrets/import", "/secrets/import", {"file": b"", "pasted": "not a secret"}, status=409, multipart=True)[1].decode()
        self.assertIn("Line 1", bad)

    @unittest.skipUnless(shutil.which("gpg"), "gpg is not installed")
    def test_exports(self):
        self.add(description="Example")
        backup = {"group": "", "passphrase": "example passphrase", "repeat": "example passphrase", "format": "backup"}
        headers, data = self.submit("/secrets/export", "/secrets/export", backup, status=200)
        self.assertRegex(headers["Content-Disposition"], r'secrets-[0-9]{8}\.gpg"')
        self.assertEqual(parse(data, passphrase="example passphrase")[0][0]["secret"], {"value": encode("example-value")})
        self.assertIn("do not match", self.submit("/secrets/export", "/secrets/export", {**backup, "repeat": "x"}, status=409)[1].decode())
        self.assertIn("Tick the box", self.submit("/secrets/export", "/secrets/export", {"format": "csv"}, status=409)[1].decode())
        _headers, data = self.submit("/secrets/export", "/secrets/export", {"format": "csv", "confirm": "1"}, status=200)
        self.assertIn(b"example/token,,,example-value,Example", data)
        self.assertEqual([record["action"] for record in self.own("log")["records"]][:2], ["exported", "exported"])

    def test_forms_are_bound_to_their_page_and_origin(self):
        path = "/secrets/" + self.add()
        other = self.token("/secrets/groups", "/secrets/groups")
        for body, origin in ((urlencode({"csrf": other}), ORIGIN), (urlencode({"csrf": self.token(path, path + "/archive")}), "https://other.example"),
                             ("csrf=", ORIGIN), ("", ORIGIN), ("csrf=a&csrf=b", ORIGIN)):
            with self.subTest(body=body[:12], origin=origin):
                self.assertEqual(self.fetch(path + "/archive", body=body.encode(), origin=origin)[0], 409)
        self.assertIsNone(next(iter(self.store.entries.values()))["archived"])
        self.assertIn("larger than", self.fetch("/secrets/new", body=b"x" * (MAX_FORM_BYTES + 1))[2].decode())

    def test_unknown_pages_and_plain_http_are_refused(self):
        for path in ("/secrets/", "/secrets/end", "/secrets/other", "/secrets/" + "a" * 32 + "/other", "/secrets/" + "a" * 31):
            with self.subTest(path=path):
                self.get(path, status=409)
        self.assertEqual(self.fetch("/secretsx")[0], 503)
        self.server.origin = "http://vm.example:9080"
        sent = len(self.messages)
        self.assertIn("need HTTPS", self.get("/secrets", status=409))
        self.assertEqual(len(self.messages), sent)

    def test_notices_explain_what_needs_attention(self):
        self.root_path = "example can use sudo without a password"
        self.add(value="same")
        self.save(value="same")
        self.store.damaged.append("x.json")
        page = re.sub(r"<[^>]+>", "", self.get("/secrets"))
        for expected in (self.root_path, "Password-required sudo is allowed", "--web-panel --privilege-broker",
                         "agent/example/token holds the same value as your secret example/token", "1 stored file"):
            self.assertIn(expected, page)

    def test_reviews_list_every_secret_and_use(self):
        self.own("group", name="example-lab", level="guarded")
        self.add("example/one", group="example-lab", attributes={"username": "admin"})
        self.add("example/two", group="example-lab", level="strict")
        request = self.ask("request", target="group", name="example-lab", reason="<i>Work</i>")
        page = render_request(self.broker.status(request["id"]), "token")
        for expected in ("Allow use of secrets", "example/one", "Reveals its value", "claude (T3 thread one)", "&lt;i&gt;Work", "1 strict secret in this group is not"):
            self.assertIn(expected, page)
        self.assertNotIn("example/two", page)
        self.decide(request)
        self.assertIn("who has access and how to end it", render_request(self.broker.status(request["id"]), "token"))
        proposal = self.ask("propose-archive", names=["example/two"], reason="Unused")
        self.assertIn("Archive secrets", render_request(self.broker.status(proposal["id"]), "token"))

    def test_the_panel_lists_secrets_beside_approvals(self):
        page = approval_page("<p>Example</p>", integrated=True, title="Secrets", section="secrets")
        self.assertRegex(page, r'<a href="/secrets" aria-current="page"')
        self.assertNotRegex(page, r'<a href="/approvals" aria-current="page"')
        with patch("common.service_tools.web_panel_features.unit_installed", return_value=False):
            for enabled in (True, False):
                with self.subTest(enabled=enabled):
                    features = discover_features(self.directory, admin=True, configured={"approvals": enabled})
                    paths = {href for href, _label, _current in panel_navigation(current="dashboard", available=features.pages)}
                    self.assertEqual("/secrets" in paths, enabled)


class ViewTests(unittest.TestCase):
    def test_each_level_raises_one_more_column(self):
        self.assertEqual([level_mark(level).count("is-low") for level in LEVELS], [3, 2, 1, 0])

    def test_log_records_read_as_sentences(self):
        for record, expected in (
                ({"action": "read", "field": "password"}, "claude read example/x"),
                ({"action": "read", "field": "totp"}, "claude read the one-time code of example/x"),
                ({"action": "sign", "seconds": 28799}, "claude connected with example/xFor 8 hours"),
                ({"action": "granted", "to": "codex", "entries": 2, "seconds": 3600}, "claude allowed the use of example/xBy codex, 2 secrets, for 1 hour"),
                ({"action": "archived", "why": "Its <b>lifetime</b> ended"}, "claude archived example/xIts &lt;b&gt;lifetime&lt;/b&gt; ended"),
                ({"action": "unknown"}, "claude unknown example/x")):
            with self.subTest(record=record):
                self.assertEqual(re.sub(r"<[^>]+>", "", event({"at": 0, "name": "example/x", "actor": "claude", "grant": "a" * 32, **record})), expected)

    def test_repeats_in_a_row_share_one_line(self):
        records = [{"at": at, "name": "example/x", "actor": actor, "action": "read", "field": "value"}
                   for at, actor in ((50, "claude"), (40, "claude"), (30, "codex"), (20, "claude"))]
        content = activity(records)
        self.assertEqual([re.sub(r"<[^>]+>", "", row) for row in re.findall(r"<div>(.*?)</div>", content)],
                         ["claude read it 2 times", "codex read it", "claude read it"])
        self.assertIn("1970-01-01T00:00:50", content)
        self.assertNotIn("1970-01-01T00:00:40", content)

    def test_times_are_relative_with_the_exact_moment_at_hand(self):
        with patch("common.service_tools.privilege_secret_views.time.time", return_value=10 * 86400):
            for value, expected in ((10 * 86400, "just now"), (10 * 86400 - 60, "1 minute ago"), (0, "10 days ago"),
                                    (17 * 86400 - 5, "in 7 days"), (10 * 86400 + 30, "in 1 minute")):
                with self.subTest(value=value):
                    self.assertIn(f">{expected}</time>", when(value))
            self.assertIn('title="01 Jan 1970, 00:00 UTC"', when(0))

    def test_the_browser_checks_names_as_the_store_does(self):
        # Browsers reject a bare dash in a class; Python reads the escaped one alike.
        self.assertNotRegex(browser_pattern(NAME_PATTERN.pattern) + browser_pattern(GROUP_PATTERN.pattern), r"[^\\]-\]")
        for pattern, values in ((NAME_PATTERN, ("example/registry-token", "a", "Example", "a//b", "a b", "a/", "-a", "a/b/c/d/e/f", "a/b/c/d/e/f/g")),
                                (GROUP_PATTERN, ("example-lab", "Example", "a/b", "-a", "a"))):
            for value in values:
                with self.subTest(value=value):
                    self.assertEqual(bool(re.fullmatch(browser_pattern(pattern.pattern), value)), bool(pattern.fullmatch(value)))


class FormTests(unittest.TestCase):
    def test_paths(self):
        for path, expected in (("/secrets", True), ("/secrets?q=x", True), ("/secrets/new", True), ("/secretsx", False), ("/", False)):
            self.assertEqual(handles(path), expected)
        self.assertGreater(body_limit("/secrets/import"), body_limit("/secrets/new"))

    def test_malformed_forms_are_rejected(self):
        kind = "multipart/form-data; boundary=x"
        for content_type, body in ((kind, b""), (kind, b"--x\r\n\r\nvalue\r\n--x--\r\n"),
                                   (kind, b'--x\r\nContent-Disposition: form-data; name="a"\r\n\r\nvalue'), ("text/plain", b"a=b"),
                                   (kind, b'--x\r\nContent-Disposition: form-data; name="a"\r\n\r\n1\r\n' * 2 + b"--x--"),
                                   ("application/x-www-form-urlencoded", b"a=\xff")):
            with self.subTest(body=body[:30]), self.assertRaises(ValueError):
                parse_form(content_type, body)
        self.assertEqual(parse_form("application/x-www-form-urlencoded", b"a=%C3%A9+b&c="), {"a": "é b".encode(), "c": b""})


if __name__ == "__main__":
    unittest.main()

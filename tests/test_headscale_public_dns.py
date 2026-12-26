"""Managed public addresses: exact names, careful adoption and private tokens."""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import io
import os
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import urllib.error
from urllib.parse import parse_qs, urlsplit

from common.service_tools import headscale_public_dns as tool
from lib.config import SetupConfig
from lib.headscale import public_dns
from lib.headscale.public_dns import COMMENT, PublicDNSError
from web import headscale_public_dns_steps as steps

TOKEN = "t" * 40
ZONE = "a" * 32
NAMES = ["vpn.example.com", "join.example.com"]
ADDRESS = "198.51.100.34"


class FakeCloudflare:
    """Answers the documented list, create and update calls for one zone."""

    def __init__(self, records=()):
        self.records = [{"id": f"{index:032x}", "type": "A", "proxied": False, "comment": None, **record}
                        for index, record in enumerate(records, 1)]
        self.calls = []

    def __call__(self, request, *, timeout):
        assert request.get_header("Authorization") == "Bearer " + TOKEN
        url = urlsplit(request.full_url)
        query = {key: values[0] for key, values in parse_qs(url.query).items()}
        method, path = request.get_method(), url.path.removeprefix("/client/v4")
        if path == "/zones":
            return self.answer([{"id": ZONE, "name": "example.com"}] if query["name"] == "example.com" else [])
        assert path.startswith(f"/zones/{ZONE}/dns_records"), path
        if method == "GET":
            found = [record for record in self.records if record["name"] == query["name"]]
            return self.answer(found, total=len(found))
        body = json.loads(request.data)
        self.calls.append((method, body["name"], body["content"]))
        if method == "POST":
            self.records.append({"id": f"{len(self.records) + 1:032x}", **body})
            return self.answer(self.records[-1])
        record = next(record for record in self.records if record["id"] == path.rsplit("/", 1)[-1])
        record.update(body)
        return self.answer(record)

    @staticmethod
    def answer(result, *, total=None):
        info = {} if total is None else {"result_info": {"total_count": total}}
        return io.BytesIO(json.dumps({"success": True, "errors": [], "result": result, **info}).encode())


class RecordTests(unittest.TestCase):
    def use(self, *records):
        fake = FakeCloudflare(records)
        self.enterContext(patch.object(public_dns, "open_direct", side_effect=fake))
        self.output = self.enterContext(redirect_stdout(io.StringIO()))
        return fake

    def test_records_are_created_direct_then_follow_a_new_address(self):
        fake = self.use()
        self.assertEqual(NAMES, public_dns.reconcile_records(TOKEN, NAMES, ADDRESS))
        self.assertEqual([(False, COMMENT, 60)] * 2, [(r["proxied"], r["comment"], r["ttl"]) for r in fake.records])
        self.assertEqual([], public_dns.reconcile_records(TOKEN, NAMES, ADDRESS))
        self.assertEqual(NAMES, public_dns.reconcile_records(TOKEN, NAMES, "198.51.100.99"))
        self.assertEqual(["POST", "POST", "PATCH", "PATCH"], [call[0] for call in fake.calls])
        self.assertEqual({"198.51.100.99"}, {record["content"] for record in fake.records})

    def test_existing_record_is_adopted_only_at_the_current_address(self):
        fake = self.use({"name": NAMES[0], "content": ADDRESS, "proxied": True})
        self.assertEqual(NAMES[:1], public_dns.reconcile_records(TOKEN, NAMES[:1], ADDRESS))
        self.assertEqual((False, COMMENT), (fake.records[0]["proxied"], fake.records[0]["comment"]))
        fake = self.use({"name": NAMES[0], "content": "203.0.113.9"})
        with self.assertRaisesRegex(PublicDNSError, "vpn.example.com already points to another address"):
            public_dns.reconcile_records(TOKEN, NAMES, ADDRESS)
        self.assertEqual([], fake.calls)

    def test_conflicting_shapes_are_reported_without_changes(self):
        for records, message in (
            ([{"name": NAMES[0], "type": "CNAME", "content": "home.example.net"}], "CNAME"),
            ([{"name": NAMES[0], "content": ADDRESS}, {"name": NAMES[0], "content": "203.0.113.9"}], "several IPv4"),
        ):
            fake = self.use(*records)
            for operation in (lambda: public_dns.check_access(TOKEN, NAMES),
                              lambda: public_dns.reconcile_records(TOKEN, NAMES, ADDRESS)):
                with self.subTest(message=message), self.assertRaisesRegex(PublicDNSError, message):
                    operation()
            self.assertEqual([], fake.calls)
        self.use({"name": NAMES[0], "type": "AAAA", "content": "2001:db8::1"})
        public_dns.check_access(TOKEN, NAMES)
        self.assertIn("IPv6", self.output.getvalue())

    def test_token_scope_and_api_errors_are_explained_without_the_token(self):
        self.use()
        with self.assertRaisesRegex(PublicDNSError, "cannot edit a Cloudflare zone for vpn.example.net"):
            public_dns.find_zone(TOKEN, "vpn.example.net")
        body = json.dumps({"success": False, "errors": [{"code": 9109, "message": "Invalid access token\x1b[0m"}]}).encode()
        refusal = urllib.error.HTTPError("https://example.com", 403, "Forbidden", None, io.BytesIO(body))
        for failure, message in ((refusal, r"Invalid access token.* \(code 9109\)"), (OSError(TOKEN), "could not be reached"),
                                 ([io.BytesIO(b"<html>")], "unexpected response")):
            with self.subTest(message=message), patch.object(public_dns, "open_direct", side_effect=failure), \
                    self.assertRaisesRegex(PublicDNSError, message) as caught:
                public_dns.find_zone(TOKEN, NAMES[0])
            self.assertNotIn(TOKEN, str(caught.exception))
            self.assertNotIn("\x1b", str(caught.exception))
        for value in ("", "short", TOKEN + "\n" + TOKEN, "bad token " + TOKEN):
            with self.assertRaises(ValueError):
                public_dns.validate_token(value)
        self.assertEqual(TOKEN, public_dns.parse_credentials(public_dns.render_credentials(TOKEN)))

    def test_only_a_global_ipv4_answer_is_used(self):
        for content, valid in ((b"h=1.1.1.1\nip=1.0.0.8\nts=1\n", True), (b"ip=192.168.1.8\n", False),
                               (b"ip=100.64.0.8\n", False), (b"ip=2606:4700::1\n", False), (b"blocked", False)):
            with self.subTest(content=content), patch.object(public_dns, "open_direct", return_value=io.BytesIO(content)):
                if valid:
                    self.assertEqual("1.0.0.8", public_dns.public_ipv4())
                else:
                    with self.assertRaisesRegex(PublicDNSError, "could not be determined"):
                        public_dns.public_ipv4()


class RefreshTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.credentials, self.state = (Path(temporary.name) / name for name in ("cloudflare", "state.json"))
        self.credentials.write_text(public_dns.render_credentials(TOKEN))
        self.address = self.enterContext(patch.object(tool, "public_ipv4", return_value=ADDRESS))
        self.reconcile = self.enterContext(patch.object(tool, "reconcile_records", return_value=NAMES))

    def refresh(self, now):
        return tool.refresh(NAMES, self.credentials, self.state, now=now)

    def test_records_are_contacted_after_changes_and_hourly(self):
        for now, address, contacted in ((0, ADDRESS, True), (300, ADDRESS, False), (600, "198.51.100.99", True),
                                        (900, "198.51.100.99", False), (4300, "198.51.100.99", True), (4000, "198.51.100.99", True)):
            with self.subTest(now=now):
                self.reconcile.reset_mock()
                self.address.return_value = address
                self.refresh(now)
                self.assertEqual(contacted, self.reconcile.called)
                self.assertGreater(self.state.stat().st_mtime, 1, "the server check reads each success")
                os.utime(self.state, (1, 1))
        self.address.side_effect = PublicDNSError("no address")
        with self.assertRaises(PublicDNSError):
            self.refresh(4300)
        self.assertEqual(1, self.state.stat().st_mtime)
        self.assertNotIn(TOKEN, self.state.read_text())

    def test_failed_update_is_retried_and_reported(self):
        self.reconcile.side_effect = PublicDNSError("Cloudflare could not be reached")
        environment = {"CREDENTIALS_DIRECTORY": str(self.credentials.parent), "STATE_DIRECTORY": str(self.state.parent)}
        with patch.dict(tool.os.environ, environment), patch.object(tool.sys, "argv", ["tool", *NAMES]), \
                redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(1, tool.main())
        self.assertIn("could not be reached", errors.getvalue())
        self.assertNotIn("revoked", errors.getvalue())
        self.assertFalse(self.state.exists())
        self.reconcile.side_effect = public_dns.TokenRefused("Invalid access token")
        with patch.dict(tool.os.environ, environment), patch.object(tool.sys, "argv", ["tool", *NAMES]), \
                redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(1, tool.main())
        self.assertIn("Invalid access token\nIf the token expired or was revoked, run basaltw credentials cloudflare", errors.getvalue())


class StepTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.payload, self.stored = root / "payload", root / "private" / "cloudflare.ini"
        self.events = []
        write = steps.write_bytes_atomic
        for name, value in {
            "PAYLOAD_FILE": str(self.payload), "CREDENTIALS": self.stored,
            "is_dry_run": lambda: False, "missing_packages": lambda packages: [], "public_ipv4": lambda: ADDRESS,
            "reconcile_records": lambda *args: self.events.append(("records", *args)) or NAMES,
            "write_bytes_atomic": lambda *args, **options: self.events.append("store") or write(*args, **options),
            "replace_units": lambda units, **options: self.events.append(("units", units)),
            "remove_units": lambda names: self.events.append(("remove", names)),
            "snapshot_unit_file": lambda path: {},
            "private_directory": lambda path: path.mkdir(mode=0o700, exist_ok=True),
        }.items():
            self.enterContext(patch.object(steps, name, value))
        self.enterContext(redirect_stdout(io.StringIO()))

    def config(self, **changes):
        return SetupConfig(**{"host": "192.0.2.10", "username": "agent", "system_type": "server_lite", "headscale": True,
                              "headscale_dns": True, "headscale_domain": NAMES[0], "headscale_onboarding_domain": NAMES[1],
                              "headscale_base_domain": "mesh.example.com", **changes})

    def test_new_token_is_stored_after_cloudflare_accepts_it(self):
        with self.assertRaisesRegex(ValueError, "basaltw credentials cloudflare"):
            steps.preflight_public_dns(self.config())
        self.payload.write_text(TOKEN + "\n")
        steps.configure_public_dns(self.config())
        self.assertEqual(("records", TOKEN, NAMES, ADDRESS), self.events[0])
        self.assertEqual(["store", "units"], [self.events[1], self.events[2][0]])
        self.assertEqual(0o600, self.stored.stat().st_mode & 0o777)
        units = self.events[2][1]
        self.assertNotIn(TOKEN, "".join(units.values()))
        self.assertIn(" ".join(NAMES), units[steps.SERVICE])
        # A later rerun needs no token and keeps the stored one.
        self.payload.unlink()
        self.events.clear()
        steps.preflight_public_dns(self.config())
        steps.configure_public_dns(self.config())
        self.assertEqual(TOKEN, self.events[0][1])

    def test_refused_token_leaves_the_stored_one(self):
        self.stored.parent.mkdir(mode=0o700)
        self.stored.write_text(public_dns.render_credentials("o" * 40))
        self.payload.write_text(TOKEN)
        with patch.object(steps, "reconcile_records", side_effect=PublicDNSError("Invalid access token")), \
                self.assertRaises(PublicDNSError):
            steps.configure_public_dns(self.config())
        self.assertIn("o" * 40, self.stored.read_text())
        self.assertEqual([], self.events)

    def test_certificates_follow_the_validation_method(self):
        self.stored.parent.mkdir(mode=0o700)
        self.stored.write_text(public_dns.render_credentials(TOKEN))
        live = self.payload.parent / "letsencrypt" / "live"
        renewal = live.parent / "renewal"
        renewal.mkdir(parents=True)
        (renewal / f"{NAMES[0]}.conf").write_text(f"dns_cloudflare_credentials = {self.stored}\n")
        (renewal / "lineage.conf").write_text("authenticator = webroot\n")
        live.mkdir()
        (live / "lineage").mkdir()
        (live / NAMES[1]).symlink_to("lineage")
        for managed, replaced in ((True, NAMES[1]), (False, NAMES[0])):
            with self.subTest(managed=managed), patch.object(steps, "LETSENCRYPT_LIVE", live), \
                    patch.object(steps, "obtain_letsencrypt_certificate", return_value=True) as obtain, \
                    patch.object(steps, "run") as run:
                config = self.config(headscale_dns=managed)
                obtain.return_value = False
                with self.assertRaisesRegex(RuntimeError, f"{replaced} still renews"):
                    steps.align_certificate_renewal(config)
                run.assert_not_called()
                self.assertTrue(self.stored.exists(), "a failed switch keeps the working renewal")
                obtain.return_value = True
                steps.align_certificate_renewal(config)
                obtain.assert_called_with([replaced], None, replace=True,
                                          dns_credentials=str(self.stored) if managed else None)
                self.assertEqual(["systemctl", "reload", "nginx"], run.call_args.args[0])
                self.assertEqual(managed, self.stored.exists())

    def test_disable_stops_updates_and_stopping_the_server_keeps_the_token(self):
        self.stored.parent.mkdir(mode=0o700)
        self.stored.write_text(public_dns.render_credentials(TOKEN))
        for config, kept in ((self.config(headscale=False), True),
                             (self.config(headscale=False, headscale_dns=False), False)):
            steps.configure_public_dns(config)
            self.assertTrue(self.stored.exists())
            steps.align_certificate_renewal(config)
            self.assertEqual(kept, self.stored.exists())
        self.assertEqual([("remove", (steps.TIMER, steps.SERVICE))] * 2, self.events)
        self.assertIsNone(steps.certificate_credentials(self.config(headscale_dns=False)))
        self.assertEqual(str(self.stored), steps.certificate_credentials(self.config()))


if __name__ == "__main__":
    unittest.main()

"""Tests for moving secrets in and out as files, and for the owner's controller command."""

from __future__ import annotations

import argparse
from contextlib import contextmanager, redirect_stderr, redirect_stdout
import csv
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from common.service_tools import secret_controller
from common.service_tools.privilege_broker import BrokerRequestRejected
from lib.privilege_client import PrivilegeRequestRejected
from lib.secret_control import add_secret_control_parser, connect, run_secret_control_command
from lib.secret_formats import MAX_IMPORT_ENTRIES, backup, decrypt, encrypt, parse, slug, to_csv
from lib.secret_store import SecretError, decode, encode
from tests.test_privilege_secrets import SecretCase

PASSPHRASE = "example passphrase"


class ParseTests(unittest.TestCase):
    def test_password_manager_columns_are_recognized(self):
        browser = b"\xef\xbb\xbfname,url,username,password,note\nExample App,https://app.example/login,admin,one,\nExample App,https://app.example,bob,\"t,wo\",Second\n"
        manager = b"folder,name,login_uri,login_username,login_password,login_totp,notes\n,,\"https://db.example,https://old.example\",admin,three,GEZDGNBV,\n,Empty,,,,,\n"
        entries, groups = parse(browser)
        self.assertEqual(groups, {})
        self.assertEqual([(entry["name"], decode(entry["secret"]["password"])) for entry in entries],
                         [("example-app", b"one"), ("example-app-bob", b"t,wo")])
        self.assertEqual(entries[1]["attributes"], {"url": "https://app.example", "username": "bob"})
        entries, _groups = parse(manager, prefix="imported/")
        self.assertEqual([(entry["name"], entry["attributes"]["url"], sorted(entry["secret"])) for entry in entries],
                         [("imported/db.example", "https://db.example", ["password", "totp"])])

    def test_exported_names_survive_and_other_slashes_do_not_nest(self):
        entries, _groups = parse(b"name,password\nexample/console,one\nHome / Router,two\n")
        self.assertEqual([(entry["name"], entry["description"]) for entry in entries], [("example/console", ""), ("home-router", "Home / Router")])

    def test_assignments(self):
        entries, _groups = parse(b"# Example\n\nREGISTRY_TOKEN=abc=\nexport DB_PASSWORD='two words'\nEMPTY=\n")
        self.assertEqual({entry["name"]: decode(entry["secret"]["value"]) for entry in entries},
                         {"registry_token": b"abc=", "db_password": b"two words"})
        with self.assertRaisesRegex(SecretError, "Line 2"):
            parse(b"A=1\nexample-secret\n")

    def test_unusable_files_are_explained_without_their_content(self):
        entry = {"name": "example", "kind": "value", "group": "", "description": "", "attributes": {}, "level": "open", "limit": None,
                 "expires": None, "secret": {"value": encode("example-value")}}
        document = {"format": "basaltwater-secrets", "version": 1, "groups": {}, "secrets": [entry]}
        for data in (b"", b"\xff\xfe\0", b"{", b'{"format": "other"}', b"name,url\nexample-value,b\n",
                     json.dumps({**document, "version": 9}).encode(), json.dumps({**document, "secrets": [entry, entry]}).encode(),
                     json.dumps({**document, "secrets": [{**entry, "kind": []}]}).encode(),
                     json.dumps({**document, "secrets": [{**entry, "name": 5}]}).encode(),
                     json.dumps({**document, "secrets": [{**entry, "secret": {"value": "example-value!"}}]}).encode(),
                     json.dumps({**document, "groups": {"example": {}}}).encode(),
                     b"\n".join(b"A%d=1" % number for number in range(MAX_IMPORT_ENTRIES + 1))):
            with self.subTest(data=data[:60]), self.assertRaises(SecretError) as raised:
                parse(data)
            self.assertNotIn("example-value", str(raised.exception))
        self.assertEqual(len(parse(json.dumps(document).encode())[0]), 1)

    def test_names_become_valid(self):
        for text, expected in (("Example App (new)", "example-app-new"), ("../..", "imported"), ("A/B", "a/b"), ("x" * 90, "x" * 63)):
            with self.subTest(text=text):
                self.assertEqual(slug(text), expected)

    @unittest.skipUnless(shutil.which("gpg"), "gpg is not installed")
    def test_encrypted_backups_need_their_passphrase(self):
        data = encrypt(b"example-value " * 9000, PASSPHRASE)
        self.assertNotIn(b"example-value", data)
        self.assertEqual(decrypt(data, PASSPHRASE), b"example-value " * 9000)
        for passphrase in ("another passphrase", "", "two\nlines"):
            with self.subTest(passphrase=passphrase), self.assertRaises(SecretError):
                decrypt(data, passphrase)
        with self.assertRaisesRegex(SecretError, "12 characters"):
            encrypt(b"", "short")


@unittest.skipUnless(shutil.which("gpg") and shutil.which("ssh-keygen"), "gpg and ssh-keygen are not installed")
class ControllerTests(SecretCase):
    def setUp(self):
        super().setUp()
        files = tempfile.TemporaryDirectory()
        self.addCleanup(files.cleanup)
        self.files = files.name
        self.path("passphrase", PASSPHRASE.encode() + b"\n")

    def path(self, name, content=None) -> str:
        path = os.path.join(self.files, name)
        if content is not None:
            with open(path, "wb") as stream:
                stream.write(content)
        return path

    def relay(self, message, **_options):
        try:
            return self.broker.dispatch(message, 0)
        except BrokerRequestRejected as exc:
            raise PrivilegeRequestRejected(str(exc)) from exc

    @contextmanager
    def connection(self, _host, _key):
        def call(name, arguments):
            with patch("common.service_tools.secret_controller.exchange", self.relay):
                response = secret_controller.answer(json.dumps({"call": name, "arguments": arguments}))
            if not response["ok"]:
                raise SecretError(response["error"])
            return response["result"]

        yield call

    def run_command(self, *argv, code=0) -> dict:
        parser = argparse.ArgumentParser()
        add_secret_control_parser(parser.add_subparsers())
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(io.StringIO()), patch("lib.secret_control.connect", self.connection):
            result = run_secret_control_command(parser.parse_args(["secrets", argv[0], "vm.example", *argv[1:], "--json"]))
        self.assertEqual(result, code, output.getvalue())
        return json.loads(output.getvalue())

    def test_an_unreachable_host_is_explained(self):
        def refused(_command, **options):
            return subprocess.Popen([sys.executable, "-c", ""], **options)

        with self.assertRaisesRegex(OSError, "did not answer"), connect("localhost", None, popen=refused) as call:
            call("overview", {})

    def test_a_backup_recreates_everything_on_an_empty_host(self):
        self.own("group", name="example-lab", level="strict", description="Example lab")
        self.own("create", name="example/key", kind="ssh-key", generate=True, group="example-lab", attributes={"username": "admin"})
        self.own("create", name="example/login", kind="login", secret={"password": encode("one"), "notes": encode("two")}, limit=3600)
        self.save("agent/example/token", lifetime=86400)
        archive, passphrase = self.path("backup.gpg"), self.path("passphrase")
        result = self.run_command("export", "--output", archive, "--passphrase-file", passphrase)
        self.assertEqual((result["exported"], result["artifacts"][0]["path"]), (3, archive))
        before = {entry["name"]: entry for entry in self.store.entries.values()}
        shutil.rmtree(self.store.root)
        self.store.entries, self.store.groups = {}, {}
        os.mkdir(self.store.root)
        self.assertEqual(self.run_command("import", archive, "--passphrase-file", passphrase)["added"], 3)
        after = {entry["name"]: entry for entry in self.store.entries.values()}
        self.assertEqual(self.store.groups, {"example-lab": {"description": "Example lab", "level": "strict"}})
        for name, entry in before.items():
            for key in ("kind", "group", "description", "attributes", "level", "limit", "secret"):
                self.assertEqual(after[name][key], entry[key], f"{name} {key}")
        self.assertAlmostEqual(after["agent/example/token"]["expires"], before["agent/example/token"]["expires"], delta=3)
        self.assertEqual(self.run_command("import", archive, "--passphrase-file", passphrase)["skipped"], 3)
        self.assertIn("exists", self.run_command("export", "--output", archive, "--passphrase-file", passphrase, code=2)["error"])

    def test_csv_holds_logins_and_text_values_only(self):
        self.own("create", name="example/key", kind="ssh-key", generate=True)
        self.own("create", name="example/binary", kind="value", secret={"value": encode(b"\xff\0")})
        self.own("create", name="example/login", kind="login", secret={"password": encode('a,"b')}, description="Example",
                 attributes={"url": "https://app.example", "username": "admin"})
        output = self.path("export.csv")
        result = self.run_command("export", "--output", output, "--csv")
        self.assertEqual((result["exported"], result["left_out"]), (1, 2))
        with open(output, encoding="utf-8", newline="") as stream:
            self.assertEqual(list(csv.DictReader(stream)), [{"name": "example/login", "url": "https://app.example", "username": "admin",
                                                             "password": 'a,"b', "note": "Example"}])

    def test_setting_creates_then_replaces(self):
        first, second = self.path("one", b"one\n"), self.path("two", b"two\n")
        self.assertFalse(self.run_command("set", "example/token", "--file", first, "--description", "Example")["replaced"])
        self.assertTrue(self.run_command("set", "example/token", "--file", second)["replaced"])
        entry = self.store.named("example/token")
        self.assertEqual((decode(entry["secret"]["value"]), entry["description"], len(entry["history"])), (b"two", "Example", 1))
        self.assertIn("--kind value", self.run_command("set", "example/token", "--kind", "login", "--generate", code=2)["error"])
        rows = self.run_command("list")["secrets"]
        self.assertEqual([row["name"] for row in rows], ["example/token"])
        self.assertNotIn(encode("two"), json.dumps(rows))

    def test_an_import_reports_problems_and_continues(self):
        self.add("example/a", "old")
        source = self.path("env", b"a=new\nb=two\n")
        result = self.run_command("import", source, "--prefix", "example", "--replace")
        self.assertEqual((result["added"], result["replaced"], result["problems"]), (1, 1, []))
        self.assertEqual(decode(self.store.named("example/a")["secret"]["value"]), b"new")
        failed = self.run_command("import", self.path("env2", b"x=1\n"), "--group", "missing", code=1)
        self.assertEqual((failed["issue"], failed["effect"], failed["added"]), ("import_incomplete", "partial", 0))
        self.assertIn("no group named missing", failed["problems"][0])

    def test_backups_leave_out_unused_groups(self):
        value = json.loads(backup([], {"unused": {"description": "", "level": "open", "count": 0}}))
        self.assertEqual((value["groups"], value["secrets"]), ({}, []))
        self.assertEqual(to_csv([]), (b"name,url,username,password,note\r\n", 0))


if __name__ == "__main__":
    unittest.main()

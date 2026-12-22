"""Tests for the agent command that saves, finds and uses stored secrets."""

from __future__ import annotations

import argparse
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
import stat
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from common.service_tools.privilege_broker import BrokerPermissionRejected, BrokerRequestRejected
from lib.privilege_client import PrivilegeBrokerUnavailable, PrivilegeRequestRejected
from lib.privilege_policy import canonical
from lib.secret_client import add_secrets_parser, current_project, read_secret, run_secrets_command
from tests.test_privilege_secrets import ONE, SecretCase


class ClientTests(SecretCase):
    def setUp(self):
        super().setUp()
        self.holder, self.decision = ONE, None
        files = tempfile.TemporaryDirectory()
        self.addCleanup(files.cleanup)
        self.files = files.name
        for target, value in (("lib.secret_client.exchange", self.exchange), ("lib.privilege_client.exchange", self.exchange),
                              ("lib.secret_client.current_project", lambda: "demo")):
            patcher = patch(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def exchange(self, message, **_options):
        if message["action"] == "status" and self.decision is not None:
            request = self.broker.dispatch(message, 1000)
            if request["state"] == "pending":
                self.decide(request, self.decision)
        try:
            return json.loads(canonical(self.broker.dispatch(json.loads(canonical(message)), 1000, holder=lambda: self.holder)))
        except (BrokerRequestRejected, BrokerPermissionRejected) as exc:
            raise PrivilegeRequestRejected(str(exc)) from exc

    def path(self, name, content=None) -> str:
        path = os.path.join(self.files, name)
        if content is not None:
            with open(path, "wb") as stream:
                stream.write(content)
        return path

    def run_command(self, *argv, code=0, text=False):
        parser = argparse.ArgumentParser()
        add_secrets_parser(parser.add_subparsers())
        output, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            result = run_secrets_command(parser.parse_args(["secrets", *argv, *([] if text or argv[0] == "exec" else ["--json"])]))
        self.assertEqual(result, code, output.getvalue() + errors.getvalue())
        self.errors = errors.getvalue()
        return output.getvalue() if text or argv[0] == "exec" else json.loads(output.getvalue())

    def child(self, script, *options, code=0) -> dict:
        """Run a child that reports what it received to a file."""
        report = self.path("report.json")
        source = f"import json,os,sys\ndef report(value): json.dump(value, open({report!r}, 'w'))\n" + script
        self.run_command("exec", *options, "--", sys.executable, "-c", source, code=code)
        with open(report, encoding="utf-8") as stream:
            return json.load(stream)

    def test_save_find_and_run_without_showing_the_value(self):
        source = self.path("value", b"example-value\n")
        saved = self.run_command("save", "agent/example/db", "--file", source, "--description", "Example database", "--username", "app",
                                 "--expires", "30d")
        self.assertEqual((saved["secret"]["level"], saved["secret"]["attributes"]), ("open", {"username": "app", "project": "demo"}))
        self.assertTrue(os.path.exists(source))
        found = self.run_command("find", "database")
        self.assertEqual(found["secrets"][0]["name"], "agent/example/db")
        self.assertNotIn("example-value", json.dumps(found))
        self.assertIn("agent/example/db  value, open, usable now", self.run_command("find", text=True))
        self.assertIn("Username: app", self.run_command("show", "agent/example/db", text=True))
        received = self.child("report([os.environ['DB'], os.environ['WHO'], open(os.environ['PATHNAME']).read(), "
                              "os.environ['PATHNAME'], oct(os.stat(os.environ['PATHNAME']).st_mode & 0o777)]); sys.exit(7)",
                              "--env", "DB=agent/example/db", "--env", "WHO=agent/example/db:username",
                              "--env", "PATHNAME=@agent/example/db", code=7)
        self.assertEqual(received[:3] + received[4:], ["example-value", "app", "example-value", "0o600"])
        self.assertFalse(os.path.exists(received[3]))

    def test_moving_a_card_file_deletes_it_only_after_saving(self):
        card = self.path("card", b"example-value")
        self.run_command("save", "example/outside", "--file", card, "--move", "--description", "Example", code=1)
        self.assertTrue(os.path.exists(card))
        saved = self.run_command("save", "agent/example/token", "--file", card, "--move", "--description", "Example")
        self.assertEqual(saved["secret"]["level"], "guarded")
        self.assertFalse(os.path.exists(card))
        self.run_command("save", "agent/other", "--generate", "--move", "--description", "Example", code=2)

    def test_logins_take_further_fields_from_files(self):
        password, notes = self.path("password", b"example-password"), self.path("notes", b"line one\nline two\n")
        self.run_command("save", "agent/login", "--kind", "login", "--file", password, "--field", f"notes={notes}", "--description", "Example")
        output = self.path("out")
        result = self.run_command("get", "agent/login", "--field", "notes", "--output", output)
        self.assertEqual(result["artifacts"][0]["path"], output)
        self.assertEqual(stat.S_IMODE(os.stat(output).st_mode), 0o600)
        with open(output, "rb") as stream:
            self.assertEqual(stream.read(), b"line one\nline two\n")
        self.assertIn("already exists", self.run_command("get", "agent/login", "--output", output, code=2)["error"])
        for field in ("value=x", "notes", f"password={password}"):
            with self.subTest(field=field):
                self.run_command("save", "agent/bad", "--kind", "login", "--file", password, "--field", field, "--description", "Example",
                                 code=2)

    def test_a_runtime_directory_of_another_account_is_skipped(self):
        self.save("agent/token")
        script = "path = os.environ['TOKEN']\nreport([os.path.dirname(os.path.dirname(path)), os.stat(path).st_mode & 0o777])"
        with patch.dict(os.environ, {"XDG_RUNTIME_DIR": self.files}):
            self.assertEqual(self.child(script, "--env", "TOKEN=@agent/token"), [self.files, 0o600])
        with patch.dict(os.environ, {"XDG_RUNTIME_DIR": self.path("missing")}):
            self.assertNotEqual(self.child(script, "--env", "TOKEN=@agent/token")[0], self.files)

    def test_a_missing_approval_names_the_next_step(self):
        self.add()
        result = self.run_command("get", "example/token", "--output", self.path("out"), code=1)
        self.assertFalse(os.path.exists(self.path("out")))
        self.assertEqual(result["issue"], "request_rejected")
        self.assertIn("basaltw agent secrets request example/token", result["error"])
        self.run_command("exec", "--env", "TOKEN=example/token", "--", "true", code=1)
        self.assertIn("--reason", self.errors)

    def test_running_can_ask_and_wait(self):
        self.add()
        self.decision = True
        self.assertEqual(self.child("report(os.environ['TOKEN'])", "--env", "TOKEN=example/token", "--reason", "Example work"),
                         "example-value")
        self.assertIn("https://vm.example:9443/requests/", self.errors)
        self.run_command("release")
        self.decision = False
        self.run_command("exec", "--env", "TOKEN=example/token", "--reason", "Example work", "--", "true", code=1)
        self.assertIn("denied", self.errors)

    def test_requesting_a_group_and_waiting(self):
        self.own("group", name="example-lab", level="guarded")
        self.add(group="example-lab")
        waiting = self.run_command("request", "--group", "example-lab", "--reason", "Example work", "--duration", "2h")
        self.assertEqual((waiting["state"], waiting["plan"]["parameters"]["seconds"]), ("pending", 7200))
        timed_out = self.run_command("request", "--group", "example-lab", "--reason", "Example work", "--wait", "0", code=124)
        self.assertEqual((timed_out["issue"], timed_out["state"]), ("wait_timeout", "pending"))
        self.decision = False
        denied = self.run_command("request", "--group", "example-lab", "--reason", "Example work", "--wait", "1m", code=1)
        self.assertEqual((denied["issue"], denied["state"], denied["stage"]), ("request_not_approved", "denied", "request"))
        self.decision = True
        granted = self.run_command("request", "--group", "example-lab", "--reason", "Example work", "--wait", "1m")
        self.assertEqual(granted["state"], "succeeded")
        self.assertIn("example-lab until", self.run_command("grants", text=True))
        self.assertEqual(self.run_command("release", granted["id"])["released"], [granted["id"]])
        self.assertIn("no approved access", self.run_command("grants", text=True))

    def test_an_ssh_key_reaches_the_command_as_a_socket(self):
        with patch("common.service_tools.privilege_secrets.public_key", return_value="ssh-ed25519 AAAA"), \
             patch("common.service_tools.privilege_secrets.generate_ssh_key", return_value="example-key"):
            self.run_command("save", "agent/key", "--kind", "ssh-key", "--generate", "--description", "Example")
        socket = self.child("report(os.environ['SSH_AUTH_SOCK'])", "--ssh", "agent/key")
        self.assertRegex(socket, r"\A/run/example-[0-9a-f]+/agent\.sock\Z")

    def test_archive_restore_edit_and_cleanup(self):
        self.add()
        self.run_command("save", "agent/token", "--generate", "--description", "Example")
        self.assertEqual(self.run_command("edit", "agent/token", "--url", "https://app.example")["secret"]["attributes"]["url"],
                         "https://app.example")
        self.assertEqual(self.run_command("archive", "agent/token", "--reason", "Unused")["archived"], ["agent/token"])
        self.assertEqual(self.run_command("find", "--archived")["total"], 1)
        self.run_command("restore", "agent/token")
        self.assertIn("--propose", self.run_command("archive", "example/token", "--reason", "Unused", code=1)["error"])
        proposed = self.run_command("archive", "example/token", "--reason", "Unused", "--propose", text=True)
        self.assertIn("Review on your own device", proposed)
        self.assertEqual(self.run_command("cleanup")["candidates"], [])

    def test_a_missing_broker_is_explained(self):
        with patch("lib.secret_client.exchange", side_effect=PrivilegeBrokerUnavailable("no socket")):
            result = self.run_command("find", code=1)
            self.assertEqual((result["issue"], "stage" in result), ("broker_unavailable", False))
            result = self.run_command("save", "agent/x", "--generate", "--description", "Example", code=1)
            self.assertEqual((result["stage"], result["effect"]), ("save", "none"))


class InputTests(unittest.TestCase):
    def test_only_a_single_line_loses_its_ending(self):
        for data, expected in ((b"one\n", b"one"), (b"one\r\n", b"one"), (b"one\ntwo\n", b"one\ntwo\n"), (b"one", b"one")):
            with self.subTest(data=data), patch("sys.stdin", SimpleNamespace(buffer=io.BytesIO(data))):
                self.assertEqual(read_secret("-"), expected)
        with patch("sys.stdin", SimpleNamespace(buffer=io.BytesIO(b"x" * 9000))), self.assertRaises(ValueError):
            read_secret("-")

    def test_every_worktree_belongs_to_the_same_project(self):
        for path, expected in (("/work/demo/.git", "demo"), ("/srv/demo.git", "demo"), ("", "")):
            with self.subTest(path=path):
                result = SimpleNamespace(returncode=0 if path else 128, stdout=path + "\n")
                self.assertEqual(current_project(lambda *_args, result=result, **_options: result), expected)


if __name__ == "__main__":
    unittest.main()

"""One Cloudflare token: created in a browser, checked, saved and used by setup."""

from __future__ import annotations

from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import basaltwater
from lib import setup_common
from lib.cache import save_setup_command
from lib.config import SetupConfig
from lib.credentials import list_workspace_credentials, load_workspace_credentials, prepare_runtime_config, set_workspace_credential
from lib.headscale import dns_token, public_dns
from lib.headscale.config import require_dns_token
from lib.headscale.public_dns import PublicDNSError, TokenRefused
from tests.test_headscale_public_dns import FakeCloudflare, TOKEN, ZONE

KEY = ("cloudflare", "example.com", "dns")
OLD = "o" * 40


class Account(FakeCloudflare):
    """A zone lookup that also counts every zone, as Cloudflare does."""

    zones = 1

    def __call__(self, request, *, timeout):
        if request.full_url.endswith("/zones?per_page=1"):
            return self.answer([{"id": ZONE, "name": "example.com"}], total=self.zones)
        return super().__call__(request, timeout=timeout)


class TokenCase(unittest.TestCase):
    def setUp(self):
        self.workspace = self.enterContext(tempfile.TemporaryDirectory())
        # The CLI tests select this workspace through the environment.
        self.enterContext(patch.dict(os.environ, {"BASALTWATER_WORKSPACE": self.workspace}))
        self.account = Account()
        self.request = self.enterContext(patch.object(public_dns, "open_direct", side_effect=self.account))
        self.prompt = self.enterContext(patch.object(dns_token.getpass, "getpass", side_effect=[TOKEN]))
        self.browser = self.enterContext(patch.object(dns_token.webbrowser, "open", return_value=True))
        self.terminal(True)
        self.output = self.enterContext(redirect_stdout(io.StringIO()))
        self.output.isatty = lambda: self.interactive

    def terminal(self, interactive, content=""):
        self.interactive = interactive
        stdin = io.StringIO(content)
        stdin.isatty = lambda: interactive
        self.enterContext(patch.object(sys, "stdin", stdin))

    def saved(self):
        return load_workspace_credentials(self.workspace).get(KEY)

    def config(self, **changes):
        return SetupConfig(**{"host": "192.0.2.10", "username": "agent", "system_type": "server_lite", "headscale": True,
                              "headscale_dns": True, "headscale_name": "mesh", "headscale_domain": "vpn.example.com",
                              "headscale_onboarding_domain": "join.example.com", "headscale_base_domain": "mesh.example.com", **changes})


class SaveTests(TokenCase):
    def test_browser_form_has_the_permission_filled_in(self):
        page = urlsplit(dns_token.token_page("example.com"))
        query = parse_qs(page.query, strict_parsing=True)
        self.assertEqual("https://dash.cloudflare.com/profile/api-tokens", f"{page.scheme}://{page.netloc}{page.path}")
        self.assertEqual([{"key": "dns", "type": "edit"}], json.loads(query.pop("permissionGroupKeys")[0]))
        self.assertEqual({"accountId": ["*"], "zoneId": ["all"], "name": ["Basaltwater DNS example.com"]}, query)
        self.assertNotIn("+", page.query)

    def test_token_is_checked_then_saved_for_its_real_zone(self):
        self.prompt.side_effect = ["curl https://api.example.com", TOKEN + "\n"]
        with patch.dict(os.environ, {"DISPLAY": ":0"}):
            self.assertEqual("example.com", dns_token.save_token("VPN.example.com.", workspace=self.workspace))
        self.browser.assert_called_once_with(dns_token.token_page("vpn.example.com"))
        self.assertEqual(TOKEN, self.saved())
        self.assertEqual(0o600, (Path(self.workspace) / "credentials.json").stat().st_mode & 0o777)
        output = self.output.getvalue()
        self.assertIn(dns_token.token_page("vpn.example.com"), output)
        self.assertIn("Try again", output)
        self.assertIn("choose the zone that contains vpn.example.com.", output)
        self.assertNotIn(TOKEN, output)
        self.assertNotIn("other zone", output)
        self.assertNotIn("control server", output)

    def test_without_a_desktop_only_the_address_is_shown(self):
        with patch.dict(os.environ), patch.object(sys, "platform", "linux"):
            for name in ("DISPLAY", "WAYLAND_DISPLAY", "BROWSER"):
                os.environ.pop(name, None)
            dns_token.save_token("example.com", workspace=self.workspace)
        self.browser.assert_not_called()
        self.assertIn(dns_token.TOKENS_URL, self.output.getvalue())

    def test_servers_to_update_and_overly_broad_tokens_are_named(self):
        set_workspace_credential("dns", OLD, self.workspace, service="cloudflare", destination="example.com")
        for host, changes in (("192.0.2.10", {}), ("192.0.2.11", {"headscale_domain": "vpn.notexample.com"}),
                              ("192.0.2.12", {"headscale_dns": False})):
            save_setup_command(self.config(host=host, **changes))
        self.account.zones = 3
        with patch("builtins.input", return_value="example.com"):
            dns_token.save_token("example.com", workspace=self.workspace)
        self.account.zones = 1
        self.assertEqual(TOKEN, self.saved())
        self.assertIn("can see 3 zones. Review its permissions and limit it to example.com", self.output.getvalue())
        self.assertIn("choose example.com.", self.output.getvalue())
        self.assertEqual(["  Send it to the control server: basaltw patch 192.0.2.10 agent"],
                         [line for line in self.output.getvalue().splitlines() if "patch" in line])
        self.prompt.side_effect = [TOKEN]
        with patch("lib.cache.load_all_setup_commands", side_effect=ValueError("unreadable")):
            dns_token.save_token("example.com", workspace=self.workspace)
        self.assertIn("Patch each control server", self.output.getvalue())

    def test_broad_and_unknown_scope_cannot_silently_replace_credentials(self):
        set_workspace_credential("dns", OLD, self.workspace, service="cloudflare", destination="example.com")
        for zones in (3, None, 0, "1"):
            self.account.zones = zones
            for interactive in (True, False):
                with self.subTest(zones=zones, interactive=interactive), patch("builtins.input", return_value="") as review:
                    self.terminal(interactive, TOKEN)
                    self.prompt.side_effect = [TOKEN]
                    with self.assertRaisesRegex(ValueError, "No Cloudflare token was saved"):
                        dns_token.save_token("example.com", workspace=self.workspace)
                    self.assertEqual(review.called, interactive)
                    self.assertEqual(OLD, self.saved())
        self.assertIn("Could not confirm", self.output.getvalue())
        self.assertNotIn(TOKEN, self.output.getvalue())

    def test_refused_or_cancelled_input_keeps_the_saved_token(self):
        set_workspace_credential("dns", OLD, self.workspace, service="cloudflare", destination="example.com")
        for answers, domain, message in (
            ([TOKEN] * 3, "example.net", "cannot edit a Cloudflare zone for example.net. No Cloudflare token was saved"),
            (["short"] * 3, "example.com", "Expected one Cloudflare API token"),
            ([KeyboardInterrupt()], "example.com", "No Cloudflare token was saved"),
            ([EOFError()], "example.com", "No Cloudflare token was saved"),
            ([dns_token.getpass.GetPassWarning()], "example.com", "No Cloudflare token was saved"),
        ):
            with self.subTest(message=message):
                self.prompt.side_effect = answers
                with self.assertRaisesRegex(ValueError, message) as caught:
                    dns_token.save_token(domain, workspace=self.workspace)
                self.assertNotIn(TOKEN, str(caught.exception))
        for domain in ("localhost", "192.0.2.10", "bad domain"):
            with self.subTest(domain=domain), self.assertRaisesRegex(ValueError, "Name the Cloudflare zone"):
                dns_token.save_token(domain, workspace=self.workspace)
        self.assertEqual(OLD, self.saved())

    def test_command_reads_a_pipe_and_shares_list_and_remove(self):
        def run(*command):
            with patch.object(sys, "argv", ["basaltw", "credentials", *command]):
                return basaltwater.main()

        self.terminal(False, TOKEN + "\n")
        self.assertEqual(0, run("cloudflare", "example.com"))
        self.prompt.assert_not_called()
        self.browser.assert_not_called()
        self.assertEqual([KEY], list_workspace_credentials(self.workspace))
        self.assertEqual(0, run("list"))
        self.assertIn("cloudflare\texample.com\tdns", self.output.getvalue())
        self.assertEqual(0, run("remove", "dns", "--service", "cloudflare", "--destination", "example.com"))
        self.assertIsNone(self.saved())
        self.terminal(False, "")
        self.assertEqual(1, run("cloudflare", "example.com"))
        self.assertNotIn(TOKEN, self.output.getvalue())
        with self.assertRaisesRegex(ValueError, "named dns"):
            set_workspace_credential("alice", TOKEN, self.workspace, service="cloudflare", destination="example.com")


class SetupTests(TokenCase):
    def save(self, domain="example.com", token=TOKEN):
        set_workspace_credential("dns", token, self.workspace, service="cloudflare", destination=domain)

    def test_setup_uses_the_closest_saved_zone_or_an_explicit_file(self):
        self.assertIsNone(prepare_runtime_config(self.config(), self.workspace).headscale_dns_token)
        self.save()
        self.save("example.net", OLD)
        config = self.config()
        runtime = prepare_runtime_config(config, self.workspace)
        self.assertEqual((TOKEN, None), (runtime.headscale_dns_token, config.headscale_dns_token))
        for command in (runtime.to_setup_command(), runtime.to_remote_args(), [json.dumps(runtime.to_dict())]):
            self.assertNotIn(TOKEN, " ".join(command))
        for changes in ({"headscale_dns": None}, {"headscale_dns": False}, {"headscale": False}):
            with self.subTest(changes=changes):
                self.assertIsNone(prepare_runtime_config(self.config(**changes), self.workspace).headscale_dns_token)
        self.save("lab.example.com", OLD)
        nested = self.config(headscale_domain="vpn.lab.example.com")
        self.assertEqual(OLD, prepare_runtime_config(nested, self.workspace).headscale_dns_token)

        path = Path(self.workspace) / "token"
        path.write_text("f" * 40 + "\n")
        config.headscale_dns_token_file = str(path)
        path.chmod(0o644)
        with self.assertRaisesRegex(ValueError, "chmod 600"):
            prepare_runtime_config(config, self.workspace)
        path.chmod(0)
        with patch("builtins.open", side_effect=PermissionError(13, "Permission denied")), \
                self.assertRaisesRegex(ValueError, "could not be read: .*: Permission denied"):
            dns_token.find_token(config, {})
        path.chmod(0o600)
        for content in (b"", b"x" * 2048, b"\xff" * 40, b"f" * 40 + b"\n" + b"f" * 40):
            path.write_bytes(content)
            with self.assertRaisesRegex(ValueError, "Expected one Cloudflare API token"):
                dns_token.find_token(config, {})
        path.write_text("f" * 40 + "\n")
        self.assertEqual("f" * 40, prepare_runtime_config(config, self.workspace).headscale_dns_token)
        self.assertEqual(TOKEN, self.saved(), "the file is used once")

    def test_token_is_requested_only_before_the_first_managed_setup(self):
        for config, previous in (
            (self.config(), self.config()), (self.config(dry_run=True), None), (self.config(headscale_dns=False), None),
            (self.config(headscale=False), None), (self.config(headscale_dns_token_file="/private/token"), None),
        ):
            require_dns_token(config, previous, workspace=self.workspace)
        self.prompt.assert_not_called()
        self.terminal(False)
        for previous in (None, self.config(headscale_dns=None)):
            with self.assertRaisesRegex(ValueError, "Save one first: basaltw credentials cloudflare example.com$"):
                require_dns_token(self.config(), previous, workspace=self.workspace)
        self.terminal(True)
        require_dns_token(self.config(), None, workspace=self.workspace)
        self.assertEqual(TOKEN, self.saved())
        require_dns_token(self.config(), None, workspace=self.workspace)
        self.prompt.assert_called_once()

    def test_setup_and_patch_stop_before_changes_when_no_token_exists(self):
        self.terminal(False)
        saved = self.config(headscale_dns=None)
        for command in ("setup", "patch"):
            parser, _, _ = basaltwater.create_basaltwater_parser(_command=command)
            profile = ["server_lite"] if command == "setup" else []
            args = parser.parse_args([command, *profile, "192.0.2.10", "agent", "--headscale-zone", "example.com",
                                      "--headscale-certificates", "--ssl-email", "operator@example.com"])
            with self.subTest(command=command), \
                    patch("basaltwater.load_setup_command", return_value=saved if command == "patch" else None), \
                    patch("basaltwater.prompt_for_missing_passwords"), patch("basaltwater.run_remote_setup") as remote:
                self.assertEqual(1, getattr(basaltwater, f"run_{command}_command")(args))
                remote.assert_not_called()
        self.assertEqual(2, self.output.getvalue().count("Save one first: basaltw credentials cloudflare example.com"))

    def test_every_hosting_checks_the_token_before_provisioning(self):
        self.save()
        prepare = setup_common.prepare_validated_runtime_config
        for name in ("mesh", None):
            config = self.config(headscale_name=name, ssl_email="operator@example.com")
            with self.subTest(name=name), patch.object(dns_token, "check_access") as check:
                prepare(config)
                check.assert_called_once_with(TOKEN, ["vpn.example.com", "join.example.com"])
                for failure, expected in (
                    (TokenRefused("Invalid token"), "Invalid token. If the saved token expired or was revoked, "
                                                    "replace it: basaltw credentials cloudflare example.com"),
                    (PublicDNSError("vpn is a CNAME record"), "vpn is a CNAME record"),
                ):
                    check.side_effect = failure
                    with self.assertRaises(ValueError) as caught:
                        prepare(config)
                    self.assertEqual(expected, str(caught.exception))
                check.reset_mock()
                config.dry_run = True
                prepare(config)
                check.assert_not_called()
        path = Path(self.workspace) / "token"
        path.write_text(OLD)
        path.chmod(0o600)
        with patch.object(dns_token, "check_access", side_effect=TokenRefused("Invalid token")), \
                self.assertRaisesRegex(ValueError, "^Invalid token$"):
            prepare(self.config(headscale_dns_token_file=str(path)))
        with patch.object(dns_token, "check_access") as check:
            prepare(self.config(headscale_dns=None))
        check.assert_not_called()

    def test_only_the_private_payload_carries_the_token(self):
        self.save()
        runtime = prepare_runtime_config(self.config(), self.workspace)
        staged = {}

        class Stop(Exception):
            pass

        def inspect(directory, tokens):
            path = Path(directory) / setup_common.HEADSCALE_DNS_PAYLOAD_DIRNAME / "token"
            staged.update(content=path.read_text(), mode=path.stat().st_mode & 0o777, tokens=" ".join(tokens))
            raise Stop

        with patch.object(setup_common, "ensure_remote_sudo", return_value=True), \
                patch.object(setup_common, "get_ssh_control_path", return_value="/unused"), \
                patch.object(setup_common, "copy_project_files"), \
                patch.object(setup_common, "_write_remote_args_file", side_effect=inspect), self.assertRaises(Stop):
            setup_common._run_remote_setup_locked(runtime)
        self.assertEqual((TOKEN, 0o600), (staged["content"], staged["mode"]))
        self.assertNotIn(TOKEN, staged["tokens"] + self.output.getvalue())


if __name__ == "__main__":
    unittest.main()

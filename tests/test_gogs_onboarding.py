"""Private Gogs onboarding with isolated Git config and mocked server operations."""

from __future__ import annotations

import argparse
import io
import json
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import call, patch
from urllib.error import HTTPError
from urllib.parse import parse_qs

from lib.gogs_cli import add_gogs_subparser, run_gogs_command
from lib.gogs_client import GogsClient
from lib.gogs_recovery import PublishedRefs
from lib.gogs_repository import trusted_ca_path


GITHUB = "https://github.com/team/project.git"
GOGS = "https://git.example.test:3000/alice/project.git"
PRIVATE = {
    "full_name": "alice/project", "private": True, "mirror": False,
    "permissions": {"push": True},
}


class TestGogsClient(unittest.TestCase):
    def setUp(self):
        self.client = GogsClient(GOGS, None, None)

    def test_token_verified_before_keyring_store_and_never_in_argv(self):
        responses = [subprocess.CompletedProcess([], 0, out, "") for out in (
            "", "", "username=alice\npassword=sampletoken\n",
        )]
        with (
            patch("lib.gogs_client.subprocess.run", side_effect=responses) as run,
            patch("sys.stdin", io.StringIO("sampletoken\n")),
            patch.object(self.client, "_api", return_value={"username": "alice"}),
        ):
            self.assertTrue(self.client.authenticate(keyring=True, token_stdin=True))
            self.assertEqual(run.call_count, 1)
            self.client.store_token()
        self.assertEqual([c.args[0][-1] for c in run.call_args_list], ["get", "store", "get"])
        for request in run.call_args_list:
            self.assertNotIn("sampletoken", repr(request.args))
            self.assertIn("host=git.example.test:3000\nusername=alice\n", request.kwargs["input"])
        self.assertIn("password=sampletoken\n", run.call_args_list[1].kwargs["input"])

    def test_refuses_mismatched_login_or_keyring_overwrite(self):
        for saved, error in (("savedtoken", ValueError), ("", RuntimeError)):
            with (
                self.subTest(saved=saved),
                patch.object(self.client, "_keyring", return_value=saved) as helper,
                patch.object(self.client, "_api", return_value={"login": "bob"}),
                patch("sys.stdin", io.StringIO("newtoken\n")),
                self.assertRaises(error),
            ):
                self.client.authenticate(keyring=True, token_stdin=True)
            helper.assert_called_once_with("get")

    def test_creation_is_empty_private_and_checked_after_post(self):
        with patch.object(self.client, "_api", side_effect=[None, {}, PRIVATE, PRIVATE]) as api:
            self.assertTrue(self.client.ensure_private(create=True))
            self.assertFalse(self.client.ensure_private(create=True))
        get = call("/repos/alice/project")
        self.assertEqual(api.call_args_list, [
            get, call("/user/repos", {"name": "project", "private": True, "auto_init": False}),
            get, get,
        ])

    def test_never_changes_visibility_owner_or_existing_mirrors(self):
        for changes in (
            {"private": False}, {"mirror": True}, {"full_name": "bob/project"},
            {"permissions": {"push": False}}, {"permissions": None},
        ):
            with (
                self.subTest(changes=changes),
                patch.object(self.client, "_api", return_value=PRIVATE | changes) as api,
                self.assertRaisesRegex(RuntimeError, "writable private"),
            ):
                self.client.ensure_private(create=True)
            api.assert_called_once()
        other = GogsClient(GOGS, "bob", None)
        with patch.object(other, "_api", return_value=None) as api, self.assertRaises(RuntimeError):
            other.ensure_private(create=True)
        api.assert_called_once()

    def test_redirect_and_unexpected_response_cannot_trigger_creation(self):
        for status in (302, 401, 403, 500):
            response = HTTPError(GOGS, status, "sensitive", {}, None)
            with (
                self.subTest(status=status),
                patch.object(self.client._opener, "open", side_effect=response) as request,
                self.assertRaisesRegex(RuntimeError, f"HTTP {status}") as raised,
            ):
                self.client.ensure_private(create=True)
            self.assertNotIn("sensitive", str(raised.exception))
            request.assert_called_once()

    def test_default_branch_uses_fresh_form_tokens_and_logs_out(self):
        action = "/alice/project/settings/branches/default_branch"
        login = b'<form method="post" action="/user/login"><input name="_csrf" value="first"></form>'
        settings = (
            f'<form method="post" action="{action}"><input name="_csrf" value="second"></form>'
        ).encode()
        responses = [(200, login), (302, b""), (200, settings), (302, b""), (302, b"")]
        with (
            patch.object(self.client, "_request", side_effect=responses) as request,
            patch("sys.stdin", io.StringIO("example password\n")),
        ):
            self.client.set_default_branch("release/test", password_stdin=True)
        calls = request.call_args_list
        self.assertEqual(parse_qs(calls[1].kwargs["data"].decode()), {
            "user_name": ["alice"], "password": ["example password"], "_csrf": ["first"],
        })
        self.assertEqual(calls[3].args, (action,))
        self.assertEqual(parse_qs(calls[3].kwargs["data"].decode()), {
            "branch": ["release/test"], "_csrf": ["second"],
        })
        self.assertEqual(calls[-1].args, ("/user/logout",))

    def test_missing_or_foreign_form_never_receives_password(self):
        page = b'<form method="post" action="https://other.invalid/"><input name="_csrf" value="x">'
        with (
            patch.object(self.client, "_request", return_value=(200, page)) as request,
            patch("lib.gogs_client._read_secret") as prompt,
            self.assertRaisesRegex(RuntimeError, "settings"),
        ):
            self.client.set_default_branch("main", password_stdin=False)
        prompt.assert_not_called()
        request.assert_called_once()


class TestGogsSetupCommand(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.enterContext(patch.dict(os.environ, {
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_ALLOW_PROTOCOL": "file",
        }))
        self.git("init", "--initial-branch=main")
        original = subprocess.run

        def local_run(command, **kwargs):
            if command[0] == "findmnt":
                return subprocess.CompletedProcess(command, 0, "ext4\n", "")
            if command[3:4] == ["lfs"]:
                return subprocess.CompletedProcess(command, 0, "", "")
            return original(command, **kwargs)

        self.enterContext(patch("lib.gogs_repository.subprocess.run", side_effect=local_run))
        parser = argparse.ArgumentParser()
        add_gogs_subparser(parser.add_subparsers())
        self.parser = parser

    def git(self, *args):
        return subprocess.run(
            ["git", "-C", str(self.root), *args], text=True, capture_output=True, check=True,
        ).stdout.strip()

    def invoke(self, *options, verify=False):
        command = ["repo-verify"] if verify else ["repo-configure", "--github-url", GITHUB, "--gogs-url", GOGS]
        args = self.parser.parse_args(["gogs", *command, str(self.root), *options, "--json"])
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = run_gogs_command(args)
        self.assertEqual(err.getvalue(), "")
        self.assertEqual(len(out.getvalue().splitlines()), 1)
        result = json.loads(out.getvalue())
        self.assertEqual(result["schema_version"], 1)
        self.assertEqual(result["ok"], code == 0)
        return code, result

    def test_preview_is_offline_and_shows_private_plan(self):
        before = self.git("config", "--local", "--list")
        with patch.object(GogsClient, "authenticate") as auth, patch("lib.gogs_cli.seed_repository") as seed:
            code, result = self.invoke(
                "--create-private", "--keyring", "--seed", "--default-branch", "main",
                "--verify", "--dry-run",
            )
        self.assertEqual(code, 0)
        self.assertEqual(result["effect"], "none")
        self.assertIn("verify", result["steps"])
        self.assertNotIn(".lfsconfig", str(result["actions"]))
        self.assertEqual(self.git("config", "--local", "--list"), before)
        auth.assert_not_called()
        seed.assert_not_called()

    def test_private_profile_is_idempotent_and_scoped_to_gogs(self):
        with (
            patch.object(GogsClient, "authenticate", return_value=False),
            patch.object(GogsClient, "ensure_private", return_value=False),
        ):
            for _ in range(2):
                code, result = self.invoke("--keyring")
                self.assertEqual(code, 0, result)
        self.assertFalse((self.root / ".lfsconfig").exists())
        for key in ("lfs.url", "lfs.pushurl"):
            self.assertEqual(self.git("config", "--local", key), GOGS + "/info/lfs")
        self.assertEqual(self.git("remote", "get-url", "--push", "--all", "origin").splitlines(), [GITHUB, GOGS])
        self.assertEqual(self.git("config", "--get-urlmatch", "credential.helper", GOGS), "libsecret")
        self.assertEqual(self.git("config", "--get-urlmatch", "credential.username", GOGS), "alice")
        self.assertEqual(self.git("config", "--get-all", "credential.https://git.example.test:3000.helper"), "libsecret")
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_explicit_shared_file_and_conflicting_existing_endpoint(self):
        self.assertEqual(self.invoke("--write-lfsconfig")[0], 0)
        self.assertIn(GOGS + "/info/lfs", (self.root / ".lfsconfig").read_text())
        (self.root / ".lfsconfig").write_text("[lfs]\nurl = https://hidden.invalid/project\n")
        self.git("add", ".lfsconfig")
        self.git("-c", "user.name=Alice", "-c", "user.email=alice@example.test", "commit", "-m", "test")
        code, result = self.invoke()
        self.assertEqual(code, 2)
        self.assertNotIn("hidden.invalid", str(result))

    def test_rejects_checkout_ca_and_malformed_or_private_pem(self):
        for location in (self.root, self.root / ".git"):
            ca = location / "ca.pem"
            ca.write_text("-----BEGIN PRIVATE KEY-----\nexample\n-----END PRIVATE KEY-----\n")
            with self.assertRaises(ValueError):
                trusted_ca_path(str(self.root), str(ca))

    def test_argument_rejection_precedes_secrets_and_effects(self):
        for options in (("--default-branch", "../wrong"), ("--token-stdin",),
                        ("--mirror-remote", "bad..name"), ("--mirror-remote", "gogs.lock"),
                        ("--create-private", "--write-lfsconfig"), ("--password-stdin",),
                        ("--keyring", "--write-lfsconfig")):
            with self.subTest(options=options), patch.object(GogsClient, "authenticate") as auth:
                code, result = self.invoke(*options)
                self.assertEqual(code, 2)
                self.assertEqual(result["effect"], "none")
                auth.assert_not_called()

    def test_disabled_lfs_uploads_block_seeding_before_creation(self):
        with patch.dict(os.environ, {"GIT_LFS_SKIP_PUSH": "1"}), patch.object(GogsClient, "authenticate") as auth:
            for mode in ([], ["--dry-run"]):
                code, result = self.invoke("--create-private", "--seed", *mode)
                self.assertEqual((code, result["stage"], result["effect"]), (2, "preflight", "none"))
            auth.assert_not_called()

    def test_shared_hooks_stop_setup_before_authentication(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(GogsClient, "authenticate") as auth:
            shared = Path(directory) / "shared-hooks"
            with patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(Path(directory) / "global")}):
                self.git("config", "--global", "core.hooksPath", str(shared))
                for mode in ([], ["--dry-run"]):
                    code, result = self.invoke("--create-private", *mode)
                    self.assertEqual((code, result["stage"], result["effect"]), (2, "preflight", "none"))
                self.assertFalse(shared.exists())
            auth.assert_not_called()

    def test_hook_links_cannot_redirect_installation(self):
        with tempfile.TemporaryDirectory() as directory:
            hooks = self.root / ".git/hooks"
            hooks.mkdir(exist_ok=True)
            external = Path(directory) / "custom"
            external.write_text("original hook")
            hook = hooks / "pre-push"
            for link in (hook.symlink_to, hook.hardlink_to):
                with self.subTest(kind=link.__name__):
                    link(external)
                    self.assertEqual(self.invoke("--dry-run")[0], 2)
                    self.assertEqual(external.read_text(), "original hook")
                    hook.unlink()
            hooks.rename(self.root / ".git/previous-hooks")
            hooks.symlink_to(directory)
            self.assertEqual(self.invoke("--dry-run")[0], 2)

    def test_unsafe_transport_stops_before_authentication_or_remote_setup(self):
        for key, value in (
            ("url.https://redirect.invalid/.insteadOf", "https://github.com/"),
            ("http.sslVerify", "false"),
            (f"http.{GOGS}/info/lfs.sslVerify", "false"),
            ("remote.origin.mirror", "true"),
            ("remote.gogs.mirror", "true"),
        ):
            with self.subTest(key=key), patch.object(GogsClient, "authenticate") as auth:
                self.git("config", key, value)
                before = self.git("config", "--local", "--list")
                code, result = self.invoke("--keyring", "--create-private", "--seed")
                self.assertEqual((code, result["effect"]), (2, "none"))
                self.assertNotIn("redirect.invalid", str(result))
                self.assertEqual(self.git("config", "--local", "--list"), before)
                auth.assert_not_called()
                self.git("config", "--unset", key)

    def test_branch_change_only_when_needed_and_read_back(self):
        refs = {"refs/heads/main": "a" * 40}
        main = PublishedRefs("main", refs)
        with (
            patch.object(GogsClient, "authenticate", return_value=False),
            patch.object(GogsClient, "ensure_private", return_value=False),
            patch.object(GogsClient, "set_default_branch") as change,
            patch.object(GogsClient, "default_branch", return_value="main"),
            patch("lib.gogs_cli.published_refs", side_effect=[PublishedRefs(None, refs), main, main]),
        ):
            self.assertEqual(self.invoke("--default-branch", "main")[0], 0)
            self.assertEqual(self.invoke("--default-branch", "main")[0], 0)
        change.assert_called_once_with("main", password_stdin=False)

    def test_unchanged_server_setting_fails_even_when_git_head_is_correct(self):
        with (
            patch.object(GogsClient, "authenticate", return_value=False),
            patch.object(GogsClient, "ensure_private", return_value=False),
            patch.object(GogsClient, "default_branch", return_value="master"),
            patch.object(GogsClient, "set_default_branch") as change,
            patch("lib.gogs_cli.published_refs", return_value=PublishedRefs("main", {"refs/heads/main": "a" * 40})),
        ):
            code, result = self.invoke("--default-branch", "main")
        change.assert_called_once()
        self.assertEqual((code, result["stage"]), (1, "default_branch"))
        self.assertEqual(result["completed"], ["configure"])

    def test_failure_after_config_keeps_receipt_and_timeout_hides_command(self):
        with patch("lib.gogs_cli.verify_repository", side_effect=RuntimeError("refs differ")):
            code, result = self.invoke("--verify")
        self.assertEqual(code, 1)
        self.assertEqual(result["completed"], ["configure"])
        self.assertEqual((result["effect"], result["stage"]), ("applied", "verify"))
        with patch("lib.gogs_cli.verify_repository", side_effect=subprocess.TimeoutExpired(["secret"], 1)):
            code, result = self.invoke(verify=True)
        self.assertEqual(code, 124)
        self.assertNotIn("secret", str(result))
        self.assertEqual(result["issue"], "wait_timeout")

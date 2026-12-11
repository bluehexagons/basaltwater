"""The panel's GitHub CLI credentials and bounded device sign-in."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from lib import agent_github


class AgentGitHubTests(unittest.TestCase):
    def test_lists_account_and_org_repositories_with_only_safe_fields(self):
        output = (
            '{"name":"player/game","private":true,"url":"https://fixture-secret"}\n'
            '{"name":"studio/tools","private":false}\n'
            '{"name":"STUDIO/tools","private":false}\n'
            '{"name":"studio/..","private":false}\n'
            '{"name":"studio/other","private":"false"}\n'
        )
        result = subprocess.CompletedProcess([], 0, output, "diagnostic")
        with patch.dict(os.environ, {"GH_TOKEN": "ambient-token", "GH_CONFIG_DIR": "/other"}), \
             patch.object(agent_github.shutil, "which", return_value="/usr/bin/gh"), \
             patch.object(agent_github, "run_captured", return_value=result) as command:
            rows = agent_github.repositories(Path("/home/fixture"))
        self.assertEqual(rows, [{"name": "player/game", "private": True}, {"name": "studio/tools", "private": False}])
        self.assertEqual(command.call_args.args[0][1:6],
                         ["api", "--hostname", "github.com", "--paginate", "user/repos?per_page=100&sort=pushed"])
        env = command.call_args.kwargs["env"]
        self.assertEqual(env["HOME"], "/home/fixture")
        self.assertNotIn("GH_TOKEN", env)
        self.assertNotIn("GH_CONFIG_DIR", env)

    def test_failed_repo_list_does_not_expose_output(self):
        result = subprocess.CompletedProcess([], 1, "secret repo", "secret provider error")
        with patch.object(agent_github.shutil, "which", return_value="/usr/bin/gh"), \
             patch.object(agent_github, "run_captured", return_value=result), \
             self.assertRaisesRegex(RuntimeError, "^Could not list repositories. Check the VM"):
            agent_github.repositories(Path("/home/fixture"))

    def test_repository_metadata_uses_canonical_identity_and_saved_login(self):
        output = '{"id":123,"name":"Team/Current-Name","private":true,"token":"private-fixture"}'
        result = subprocess.CompletedProcess([], 0, output, "diagnostic")
        with patch.dict(os.environ, {"GH_TOKEN": "ambient-token", "GH_CONFIG_DIR": "/other"}), \
             patch.object(agent_github.shutil, "which", return_value="/usr/bin/gh"), \
             patch.object(agent_github, "run_captured", return_value=result) as command:
            info = agent_github.repository_info(Path("/home/fixture"), "team/old-name")
        self.assertEqual(info, {"id": 123, "name": "Team/Current-Name", "private": True})
        self.assertEqual(command.call_args.args[0][1:5], ["api", "--hostname", "github.com", "repos/team/old-name"])
        self.assertNotIn("GH_TOKEN", command.call_args.kwargs["env"])
        self.assertNotIn("GH_CONFIG_DIR", command.call_args.kwargs["env"])

    def test_repository_metadata_rejects_bad_name_and_hides_provider_errors(self):
        result = subprocess.CompletedProcess([], 1, "private stdout", "private stderr")
        with patch.object(agent_github.shutil, "which", return_value="/usr/bin/gh"), \
             patch.object(agent_github, "run_captured", return_value=result) as command:
            with self.assertRaises(ValueError):
                agent_github.repository_info(Path("/home/fixture"), "https://example.test/other/project")
            command.assert_not_called()
            with self.assertRaisesRegex(RuntimeError, "^GitHub repository details are unavailable$"):
                agent_github.repository_info(Path("/home/fixture"), "owner/game")

    def wait_for(self, login, state):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            snapshot = login.snapshot()
            if snapshot[0] == state:
                return snapshot
            time.sleep(0.02)
        self.fail(f"GitHub sign-in did not reach {state}. Last state was {login.snapshot()[0]}.")

    def test_device_login_captures_code_and_clears_it_when_completed_or_cancelled(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            gh = home / "gh"
            gh.write_text(
                "#!/bin/sh\n"
                '[ "$*" = "auth login --hostname github.com --web" ] || exit 42\n'
                '[ "$GH_PROMPT_DISABLED" = "1" ] && [ -z "$GH_TOKEN" ] || exit 43\n'
                "printf 'private provider output\\n! First copy your one-time code: ABCD-1234\\n' >&2\n"
                'while [ ! -e "$HOME/approved" ]; do sleep 0.05; done\n'
            )
            gh.chmod(0o700)
            checking, checked = threading.Event(), threading.Event()

            def verify():
                checking.set()
                checked.wait(5)
                return "complete", "fixture-user"

            login = agent_github.GitHubLogin(home, verify)
            self.addCleanup(login.cancel)
            self.addCleanup(checked.set)
            with patch.object(agent_github.shutil, "which", return_value=str(gh)):
                login.start()
                self.assertEqual(self.wait_for(login, "authorize"), ("authorize", "ABCD-1234"))
                login.start()
                self.assertEqual(login.snapshot(), ("authorize", "ABCD-1234"))
                login.cancel()
                self.assertEqual(self.wait_for(login, "cancelled"), ("cancelled", ""))
                self.assertFalse(checking.is_set())
                login.start()
                self.assertEqual(self.wait_for(login, "authorize"), ("authorize", "ABCD-1234"))
                (home / "approved").touch()
                self.assertTrue(checking.wait(5))
                self.assertEqual(login.snapshot(), ("verifying", ""))
                login.start()
                login.check()
                checked.set()
                self.assertEqual(self.wait_for(login, "complete"), ("complete", "fixture-user"))

    def test_saved_login_check_can_report_rejection_without_starting_a_new_login(self):
        login = agent_github.GitHubLogin(Path("/home/fixture"), lambda: ("rejected", ""))
        with patch.object(agent_github.subprocess, "Popen") as start:
            login.check()
            self.assertEqual(self.wait_for(login, "rejected"), ("rejected", ""))
        start.assert_not_called()

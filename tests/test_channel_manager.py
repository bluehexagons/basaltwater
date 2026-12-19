"""Tests for managed installation channel selection and upgrades."""

from __future__ import annotations

import errno
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from lib import channel_manager
from lib.remote_utils import CommandTimeoutError
from lib.channel_manager import ChannelError, get_channel_info, switch_channel, upgrade_channel
from lib.runtime_source import require_runtime_source
from lib.validation import validate_channel


def _git(cwd: str, *arguments: str) -> str:
    result = subprocess.run(
        ["git", *arguments],
        cwd=cwd,
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise AssertionError(result.stderr)
    return result.stdout.strip()


class TestChannelValidation(unittest.TestCase):
    def test_read_only_validation_tolerates_only_unreadable_private_bytecode(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir).resolve()
            cache = root / "lib" / "__pycache__"
            cache.parent.mkdir(mode=0o755)
            cache.mkdir(mode=0o700)
            other = root / "other"
            other.mkdir(mode=0o700)
            scandir = os.scandir
            denied = {str(cache)}

            def scan(path):
                if path in denied:
                    raise PermissionError(errno.EACCES, "permission denied", path)
                return scandir(path)

            with patch("lib.runtime_source.os.scandir", side_effect=scan):
                require_runtime_source(root, allow_unreadable_bytecode=True)
                with self.assertRaises(PermissionError):
                    require_runtime_source(root)
                denied.add(str(other))
                with self.assertRaises(PermissionError):
                    require_runtime_source(root, allow_unreadable_bytecode=True)
                denied.remove(str(other))
                cache.chmod(0o750)
                with self.assertRaises(PermissionError):
                    require_runtime_source(root, allow_unreadable_bytecode=True)
                cache.chmod(0o722)
                with self.assertRaisesRegex(ValueError, "Unsafe privileged source entry"):
                    require_runtime_source(root, allow_unreadable_bytecode=True)

    def test_git_timeout_is_bounded_and_reported(self) -> None:
        with patch.object(channel_manager, 'run', side_effect=CommandTimeoutError('git fetch', 300)) as run:
            with self.assertRaisesRegex(ChannelError, 'saved channel state is unchanged'):
                channel_manager._run_git('/repository', ['fetch', 'origin'])
        self.assertEqual(run.call_args.kwargs['timeout'], 300)
        self.assertEqual(run.call_args.args[0][:3], ['env', 'GIT_TERMINAL_PROMPT=0', 'git'])

    def test_system_git_only_scopes_the_header_to_network_fetches(self):
        from lib.github_api import GitHubCredential

        credential = GitHubCredential("GH_TOKEN", "fictional-channel-token")
        configs = []

        def run(command, **kwargs):
            config = next(arg.split("=", 1)[1] for arg in command if arg.startswith("GIT_CONFIG_GLOBAL="))
            if "get-url" in command:
                self.assertEqual(config, os.devnull)
                return subprocess.CompletedProcess(command, 0, channel_manager.OFFICIAL_SOURCE_URL + "\n", "")
            configs.append(Path(config))
            self.assertIn(credential.basic(), Path(config).read_text())
            self.assertIn("safe.directory=/example/checkout", command)
            self.assertNotIn(credential.basic(), repr(command))
            return subprocess.CompletedProcess(command, 0, "", "")

        with (patch.object(channel_manager, "_system_source", return_value=True),
              patch.object(channel_manager, "run", side_effect=run),
              patch("lib.github_api.resolve_github_credential", return_value=credential)):
            channel_manager._fetch_origin("/example/checkout")
        self.assertEqual(len(configs), 1)
        self.assertFalse(configs[0].exists())

    def test_accepts_supported_channels(self) -> None:
        for channel in [
            "stable",
            "dev",
            "v1.2.3",
            "branch-main",
            "branch-feature/example",
            "commit-0123456",
        ]:
            self.assertEqual(validate_channel(channel), channel)

    def test_rejects_unsafe_or_unknown_channels(self) -> None:
        for channel in [
            "",
            "latest",
            "branch-../main",
            "branch-feature//example",
            "v1.2",
            "commit-not-a-hash",
        ]:
            with self.assertRaises(ValueError, msg=channel):
                validate_channel(channel)


class TestChannelManager(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        root = self.directory.name
        self.seed = os.path.join(root, "seed")
        self.remote = os.path.join(root, "remote.git")
        self.repo = os.path.join(root, "repo")

        os.makedirs(self.seed)
        _git(self.seed, "init", "--initial-branch=main")
        _git(self.seed, "config", "user.email", "tests@example.invalid")
        _git(self.seed, "config", "user.name", "basaltwater tests")
        with open(os.path.join(self.seed, ".gitignore"), "w", encoding="utf-8") as file_obj:
            file_obj.write(".basaltwater/\n")
        with open(os.path.join(self.seed, "version.txt"), "w", encoding="utf-8") as file_obj:
            file_obj.write("1.0\n")
        with open(os.path.join(self.seed, "basaltwater.py"), "w", encoding="utf-8") as file_obj:
            file_obj.write("# Basaltwater source fixture\n")
        _git(self.seed, "add", ".")
        _git(self.seed, "commit", "-m", "initial")
        _git(self.seed, "tag", "v1.0.0")

        _git(self.seed, "checkout", "-b", "feature/example")
        with open(os.path.join(self.seed, "feature.txt"), "w", encoding="utf-8") as file_obj:
            file_obj.write("feature\n")
        _git(self.seed, "add", "feature.txt")
        _git(self.seed, "commit", "-m", "feature")
        self.feature_commit = _git(self.seed, "rev-parse", "HEAD")
        _git(self.seed, "checkout", "main")
        with open(os.path.join(self.seed, "version.txt"), "w", encoding="utf-8") as file_obj:
            file_obj.write("1.1\n")
        _git(self.seed, "add", "version.txt")
        _git(self.seed, "commit", "-m", "release")
        _git(self.seed, "tag", "v1.1.0")

        _git(root, "init", "--bare", "--initial-branch=main", self.remote)
        _git(self.seed, "remote", "add", "origin", self.remote)
        _git(self.seed, "push", "origin", "--all")
        _git(self.seed, "push", "origin", "--tags")
        _git(root, "clone", self.remote, self.repo)

    def tearDown(self) -> None:
        self.directory.cleanup()

    def test_stable_selects_highest_release_and_branch_channel(self) -> None:
        stable = switch_channel(self.repo, "stable")
        self.assertEqual(stable["channel"], "stable")
        self.assertEqual(stable["commit"], _git(self.repo, "rev-parse", "v1.1.0"))

        branch = switch_channel(self.repo, "branch-feature/example")
        self.assertEqual(branch["commit"], self.feature_commit)

    def test_pre_rename_source_is_refused_without_changing_head(self) -> None:
        previous = _git(self.repo, "rev-parse", "HEAD")
        _git(self.seed, "rm", "basaltwater.py")
        _git(self.seed, "commit", "-m", "fixture without new entry")
        _git(self.seed, "tag", "v0.2.0")
        _git(self.seed, "push", "origin", "--tags")
        with self.assertRaisesRegex(ChannelError, "predates Basaltwater"):
            switch_channel(self.repo, "v0.2.0")
        self.assertEqual(_git(self.repo, "rev-parse", "HEAD"), previous)

    def test_exact_preview_tag_reports_version_and_stable_skips_preview(self) -> None:
        tag = "v1.2.0-rc.1"
        with open(os.path.join(self.seed, "pyproject.toml"), "w", encoding="utf-8") as metadata:
            metadata.write('[project]\nversion = "1.2.0rc1"\n')
        _git(self.seed, "add", "pyproject.toml")
        _git(self.seed, "commit", "-m", "preview version metadata")
        _git(self.seed, "tag", tag)
        _git(self.seed, "push", "origin", "--tags")

        switch_channel(self.repo, tag)
        info = get_channel_info(self.repo)
        self.assertEqual(info["channel"], tag)
        self.assertEqual(info["commit"], _git(self.seed, "rev-parse", tag))
        self.assertEqual(info["version"], "1.2.0rc1")

        stable = switch_channel(self.repo, "stable")
        self.assertEqual(stable["commit"], _git(self.seed, "rev-parse", "v1.1.0"))

    def test_dev_upgrade_follows_main(self) -> None:
        switch_channel(self.repo, "dev")
        previous = _git(self.repo, "rev-parse", "HEAD")
        with open(os.path.join(self.seed, "version.txt"), "w", encoding="utf-8") as file_obj:
            file_obj.write("1.2\n")
        _git(self.seed, "add", "version.txt")
        _git(self.seed, "commit", "-m", "development update")
        _git(self.seed, "push", "origin", "main")

        result = upgrade_channel(self.repo)
        self.assertTrue(result["updated"])
        self.assertNotEqual(result["commit"], previous)
        self.assertEqual(result["commit"], _git(self.repo, "rev-parse", "origin/main"))

    def test_interrupted_switch_reconciles_checkout_before_upgrade(self) -> None:
        previous = switch_channel(self.repo, "dev")["commit"]
        save = channel_manager._save_state
        for failure in ("before-checkout", "before-save", "after-save"):
            with self.subTest(failure=failure):
                switch_channel(self.repo, "dev")

                def interrupted_save(repo, target):
                    if failure == "after-save":
                        save(repo, target)
                    raise OSError(errno.ENOSPC, "fixture state write failed")

                if failure == "before-checkout":
                    interruption = patch.object(channel_manager, "_checkout", side_effect=KeyboardInterrupt)
                    error = KeyboardInterrupt
                else:
                    interruption = patch.object(channel_manager, "_save_state", side_effect=interrupted_save)
                    error = OSError
                with interruption, self.assertRaises(error):
                    switch_channel(self.repo, "branch-feature/example")
                with self.assertRaisesRegex(ChannelError, "Channel update is incomplete"):
                    get_channel_info(self.repo)
                result = upgrade_channel(self.repo)
                committed = failure != "before-checkout"
                self.assertEqual(result["channel"], "branch-feature/example" if committed else "dev")
                self.assertEqual(result["commit"], self.feature_commit if committed else previous)
                self.assertEqual(get_channel_info(self.repo)["channel"], result["channel"])

    def test_system_channel_refuses_an_alternate_origin(self) -> None:
        previous = _git(self.repo, "rev-parse", "HEAD")
        with patch.object(channel_manager, "_system_source", return_value=True), \
                patch.object(channel_manager, "_require_system_source"):
            with self.assertRaisesRegex(ChannelError, "System channel updates require"):
                switch_channel(self.repo, "dev")
        self.assertEqual(_git(self.repo, "rev-parse", "HEAD"), previous)
        self.assertFalse(os.path.exists(channel_manager.channel_state_path(self.repo)))

    def test_system_channel_rejects_source_that_tracks_runtime_state(self) -> None:
        previous = _git(self.repo, "rev-parse", "HEAD")
        state = os.path.join(self.seed, "state")
        os.mkdir(state)
        with open(os.path.join(state, "example.json"), "w", encoding="utf-8") as handle:
            handle.write("{}")
        _git(self.seed, "add", "state")
        _git(self.seed, "commit", "-m", "source conflicts with runtime data")
        _git(self.seed, "push", "origin", "main")
        _git(self.repo, "fetch", "origin")
        with patch.object(channel_manager, "_system_source", return_value=True), \
                patch.object(channel_manager, "_require_system_source"), \
                patch.object(channel_manager, "_fetch_origin"):
            with self.assertRaisesRegex(ChannelError, "Unsafe or reserved source entry"):
                switch_channel(self.repo, "dev")
        self.assertEqual(_git(self.repo, "rev-parse", "HEAD"), previous)
        self.assertFalse(os.path.exists(os.path.join(self.repo, "state")))

    def test_commit_channel_and_dirty_worktree_are_handled(self) -> None:
        result = switch_channel(self.repo, f"commit-{self.feature_commit}")
        self.assertEqual(result["commit"], self.feature_commit)
        self.assertEqual(get_channel_info(self.repo)["channel"], f"commit-{self.feature_commit}")

        with open(os.path.join(self.repo, "local.txt"), "w", encoding="utf-8") as file_obj:
            file_obj.write("do not overwrite\n")
        with self.assertRaises(ChannelError):
            switch_channel(self.repo, "dev")

    def test_managed_worktrees_are_ignored_while_source_edits_still_block_upgrade(self) -> None:
        ignore_path = os.path.join(os.path.dirname(__file__), "..", ".gitignore")
        with open(ignore_path, encoding="utf-8") as source:
            rules = source.read()
        with open(os.path.join(self.seed, ".gitignore"), "w", encoding="utf-8") as target:
            target.write(rules)
        _git(self.seed, "add", ".gitignore")
        _git(self.seed, "commit", "-m", "installation ignore rules")
        _git(self.seed, "push", "origin", "main")
        switch_channel(self.repo, "dev")

        workspace = os.path.join(self.repo, "worktrees", "project", "task")
        _git(self.repo, "worktree", "add", "--detach", workspace, "HEAD")
        previous = _git(workspace, "rev-parse", "HEAD")
        self.assertEqual(_git(self.repo, "status", "--porcelain"), "")
        upgrade_channel(self.repo)
        self.assertEqual(_git(workspace, "rev-parse", "HEAD"), previous)

        source_path = os.path.join(self.repo, "version.txt")
        with open(source_path, "w", encoding="utf-8") as source:
            source.write("local source edit\n")
        with self.assertRaises(ChannelError) as raised:
            upgrade_channel(self.repo)
        self.assertIn(self.repo, str(raised.exception))
        with open(source_path, encoding="utf-8") as source:
            self.assertEqual(source.read(), "local source edit\n")


if __name__ == "__main__":
    unittest.main()

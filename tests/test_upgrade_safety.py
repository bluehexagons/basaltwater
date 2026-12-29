"""Regression tests for safety boundaries used during setup upgrades."""

from __future__ import annotations

from contextlib import redirect_stdout
import io
import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from plugins.common import get_common_steps
from lib.config import SetupConfig
from lib.setup_common import prepare_deployments, run_remote_setup


def _config(**overrides: object) -> SetupConfig:
    values: dict[str, object] = {
        "host": "example.com",
        "username": "alice",
        "system_type": "server_web",
    }
    values.update(overrides)
    return SetupConfig(**values)


class TestDeploymentPreflight(unittest.TestCase):
    @patch("lib.setup_common.clone_repository")
    def test_dry_run_validates_staged_manifest(
        self, mock_clone: MagicMock
    ) -> None:
        config = _config(
            dry_run=True,
            deploy_specs=[["example.com", "https://example.com/app.git"]],
        )
        with tempfile.TemporaryDirectory() as repo_dir, tempfile.TemporaryDirectory() as target_dir:
            with open(os.path.join(repo_dir, "basaltwater.json"), "w", encoding="utf-8") as handle:
                handle.write('{"version": 1, "components": []}\n')
            mock_clone.return_value = (repo_dir, "abc123")

            with self.assertRaisesRegex(ValueError, "non-empty array"):
                prepare_deployments(config, target_dir)

    @patch("lib.setup_common.clone_repository", return_value=None)
    def test_any_clone_failure_aborts_staging(self, _mock_clone: MagicMock) -> None:
        config = _config(
            deploy_specs=[["example.com", "https://example.com/app.git"]]
        )

        with tempfile.TemporaryDirectory() as target_dir:
            with self.assertRaisesRegex(RuntimeError, "no target changes were started"):
                prepare_deployments(config, target_dir)

    def test_staging_errors_return_failure_and_clean_up_before_transport(self) -> None:
        config = _config(
            host="localhost", dry_run=True,
            deploy_specs=[["example.com", "https://example.com/app.git"]],
        )
        for error in (RuntimeError("fetch failed"), ValueError("invalid manifest"), OSError("disk full")):
            with self.subTest(error=error), tempfile.TemporaryDirectory() as directory:
                build_dir = os.path.join(directory, "build")
                os.mkdir(build_dir)
                output = io.StringIO()
                with patch("lib.setup_common.copy_project_files"), \
                     patch("lib.setup_common.tempfile.mkdtemp", return_value=build_dir), \
                     patch("lib.setup_common.prepare_deployments", side_effect=error), \
                     patch("lib.setup_common.run_streamed") as transport, \
                     redirect_stdout(output):
                    self.assertEqual(run_remote_setup(config), 1)
                transport.assert_not_called()
                self.assertIn(f"Error preparing deployments: {error}", output.getvalue())
                self.assertFalse(os.path.exists(build_dir))

    @patch("lib.setup_common.clone_repository")
    def test_ruby_repository_aborts_before_remote_setup(
        self, mock_clone: MagicMock
    ) -> None:
        config = _config(
            deploy_specs=[["legacy.example.com", "https://example.com/legacy.git"]]
        )
        with tempfile.TemporaryDirectory() as repo_dir, tempfile.TemporaryDirectory() as target_dir:
            with open(os.path.join(repo_dir, "Gemfile"), "w", encoding="utf-8") as handle:
                handle.write("source 'https://rubygems.org'\n")
            mock_clone.return_value = (repo_dir, "abc123")

            with self.assertRaisesRegex(RuntimeError, "no longer supported"):
                prepare_deployments(config, target_dir)

            self.assertFalse(os.path.exists(os.path.join(target_dir, "legacy.commit")))


class TestSshKeyUpgrade(unittest.TestCase):
    def test_setup_keeps_user_authorizations_independent_of_root(self) -> None:
        steps = [step.__name__ for _, step in get_common_steps(_config())]
        self.assertIn("generate_ssh_key", steps)
        self.assertNotIn("copy_ssh_keys_to_user", steps)


if __name__ == "__main__":
    unittest.main()

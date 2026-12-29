"""Tests for generic backup declarations and storage-operation composition."""

from __future__ import annotations

import argparse
import shlex
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from lib.arg_parser import add_setup_arguments, create_setup_argument_parser
from lib.config import SetupConfig
from lib.runtime_config import RuntimeConfig
from lib.setup_common import prepare_validated_runtime_config
from lib.storage_routines import validate_configured_storage_specs
from lib.task_utils import BackupOptions, get_all_storage_paths, parse_backup_options
from lib.setup_rules.storage import validate_backup_specs
from remote_setup import config_from_remote_args


class BackupConfigTest(unittest.TestCase):
    def test_controller_and_target_reject_shared_cadence_endpoints(self) -> None:
        fields = ["--sync", "/srv/a", "/srv/b", "daily", "--backup", "/srv/a/", "/srv/b", "weekly"]
        controller = create_setup_argument_parser("setup", for_remote=False)
        args = controller.parse_args(["target", "agent", "--dry-run", *fields])
        config = SetupConfig.from_args(args, "server_dev")
        with patch("lib.setup_common.prepare_runtime_config", return_value=config), \
                self.assertRaisesRegex(ValueError, "Duplicate sync or backup endpoints"):
            prepare_validated_runtime_config(config, None)
        target = create_setup_argument_parser("target setup", for_remote=True)
        remote_args = target.parse_args(["--system-type", "server_dev", "--username", "agent", *fields])
        with self.assertRaisesRegex(ValueError, "Duplicate sync or backup endpoints"):
            config_from_remote_args(remote_args)

    def test_backup_flag_round_trips_through_setup_command(self) -> None:
        config = SetupConfig(
            host="target",
            username="agent",
            system_type="server_dev",
            backup_specs=[["/srv/workspace", "/srv/backups/workspace", "daily"]],
        )
        command = " ".join(config.to_setup_command())
        self.assertIn("--backup /srv/workspace /srv/backups/workspace daily", command)
        validate_backup_specs(config.backup_specs)

    def test_options_reach_both_generated_commands_and_saved_state(self) -> None:
        spec = ["/srv/workspace", "/mnt/storage/backups/workspace", "daily", "keep=14", "git=include"]
        parser = create_setup_argument_parser("setup", for_remote=False)
        args = parser.parse_args(["target", "agent", "--backup", *spec])
        config = SetupConfig.from_args(args, "server_dev")
        self.assertEqual(config.backup_specs, [spec])
        validate_backup_specs(config.backup_specs)
        self.assertIn(" ".join(["--backup", *spec]), " ".join(config.to_setup_command()))
        remote = create_setup_argument_parser("target setup", for_remote=True).parse_args(
            shlex.split(" ".join(config.to_remote_args())))
        self.assertEqual(remote.backup_specs, [spec])
        self.assertEqual(RuntimeConfig.from_setup_config(config).to_dict()["backup_specs"], [spec])

    def test_options_are_checked(self) -> None:
        path = ["/srv/a", "/srv/b", "daily"]
        self.assertEqual(parse_backup_options([]), BackupOptions())
        self.assertEqual(parse_backup_options(["git=include", "keep=7"]).fields(), ["keep=7", "git=include"])
        for spec in (path[:2], [*path, "keep=0"], [*path, "keep=1001"], [*path, "keep=07"], [*path, "keep=1", "keep=2"],
                     [*path, "git=yes"], [*path, "weekly"], ["/srv/a", "/srv/a/b", "daily", "keep=7"]):
            with self.subTest(spec=spec), self.assertRaises(ValueError):
                validate_backup_specs([spec])

    def test_restore_points_need_their_own_directory(self) -> None:
        backup = ["/srv/a", "/srv/backups/a", "daily", "keep=7"]
        def check(**specs) -> None:
            validate_configured_storage_specs(SimpleNamespace(**{
                "sync_specs": None, "backup_specs": [backup], "scrub_specs": None, **specs}))
        check(sync_specs=[["/srv/backups/a", "/mnt/replica", "daily"]],
              scrub_specs=[["/srv/a", "/srv/parity", "10%", "weekly"]])
        for specs in ({"scrub_specs": [["/srv/backups", "/srv/parity", "10%", "weekly"]]},
                      {"scrub_specs": [["/srv/a", "/srv/backups/a/parity", "10%", "weekly"]]},
                      {"sync_specs": [["/srv/c", "/srv/backups", "daily"]]},
                      {"backup_specs": [backup, ["/srv/c", "/srv/backups/a/c", "daily"]]}):
            with self.subTest(specs=specs), self.assertRaisesRegex(ValueError, "need their own directory"):
                check(**specs)
        check(backup_specs=[backup[:3]], scrub_specs=[["/srv/backups", "/srv/parity", "10%", "weekly"]])

    def test_runtime_keeps_backup_jobs_separate_but_executes_them_with_sync(self) -> None:
        runtime = RuntimeConfig(
            username="agent",
            sync_specs=[["/srv/git", "/srv/backups/git", "weekly"]],
            scrub_specs=[],
            notify_specs=[],
            backup_specs=[["/srv/workspace", "/srv/backups/workspace", "daily"]],
        )
        self.assertEqual(len(runtime.all_sync_specs()), 2)
        self.assertTrue(runtime.has_storage_ops())
        self.assertEqual(
            get_all_storage_paths(runtime),
            ["/srv/backups/git", "/srv/backups/workspace", "/srv/git", "/srv/workspace"],
        )

    def test_setup_parser_accepts_repeatable_backup_jobs(self) -> None:
        parser = argparse.ArgumentParser()
        add_setup_arguments(parser, include_system_type=True)
        args = parser.parse_args(
            [
                "server_dev",
                "target",
                "agent",
                "--backup",
                "/srv/a",
                "/srv/b",
                "daily",
                "--backup",
                "/srv/c",
                "/srv/d",
                "weekly",
            ]
        )
        self.assertEqual(
            args.backup_specs,
            [["/srv/a", "/srv/b", "daily"], ["/srv/c", "/srv/d", "weekly"]],
        )


if __name__ == "__main__":
    unittest.main()

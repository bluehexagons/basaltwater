"""Tests for obsolete workspace configuration cleanup."""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import basaltwater
from lib.cache import _cache_path_for_host
from lib.config import SetupConfig
from lib.config_cleanup import inspect_cleanup, run_cleanup
from lib.proxmox_hosts import ProxmoxHost, get_proxmox_hosts_path


class TestConfigCleanup(unittest.TestCase):
    def _write_json(self, path: Path, value: object) -> None:
        path.write_text(json.dumps(value), encoding="utf-8")

    def _setup(self, workspace: str) -> Path:
        path = Path(_cache_path_for_host("node", workspace))
        path.parent.mkdir()
        config = SetupConfig(host="node", username="agent", system_type="server_lite")
        self._write_json(path, {"host": config.host, "system_type": config.system_type, "args": config.to_dict()})
        return path

    def test_validator_failure_never_marks_a_setup_obsolete(self):
        with tempfile.TemporaryDirectory() as directory:
            setup = self._setup(directory)
            original = setup.read_bytes()
            with patch.object(SetupConfig, "from_dict", side_effect=RuntimeError("private details")), \
                    contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(run_cleanup(workspace=directory, assume_yes=True), 1)
            self.assertNotIn("private details", output.getvalue())
            self.assertEqual(setup.read_bytes(), original)
            self.assertFalse((Path(directory) / "cleanup-backups").exists())

    def test_setup_validation_matches_cache_reader_and_protects_other_hosts(self):
        with tempfile.TemporaryDirectory() as directory:
            setup = self._setup(directory)
            record = json.loads(setup.read_bytes())
            self.assertFalse(inspect_cleanup(directory).findings)
            self._write_json(setup, {**record, "tags": [1]})
            self.assertEqual(len(inspect_cleanup(directory).setup_findings), 1)
            for change in ({"version": 2}, {"host": "other"}, {"host": "other", "args": None}):
                with self.subTest(change=change):
                    self._write_json(setup, {**record, **change})
                    self.assertEqual(run_cleanup("node", workspace=directory, assume_yes=True), 1)
                    self.assertEqual(json.loads(setup.read_bytes()), {**record, **change})

    def test_ambiguous_or_unknown_registry_stops_before_other_cleanup(self):
        with tempfile.TemporaryDirectory() as directory:
            setup = self._setup(directory)
            setup.write_text("broken")
            registry = Path(get_proxmox_hosts_path(directory))
            for content in (
                '[{"name":"node","name":"other"}]', '[{"data":1e999}]',
                '[{"schema_version":2}]', '{"version":2,"hosts":[]}',
            ):
                with self.subTest(content=content):
                    registry.write_text(content)
                    self.assertEqual(run_cleanup(workspace=directory, assume_yes=True), 1)
                    self.assertEqual(registry.read_text(), content)
                    self.assertTrue(setup.exists())
                    self.assertFalse((Path(directory) / "cleanup-backups").exists())

    def test_targeted_cleanup_requires_an_unambiguous_registry_match(self):
        with tempfile.TemporaryDirectory() as directory:
            registry = Path(get_proxmox_hosts_path(directory))
            records = [ProxmoxHost("node", "192.0.2.1").to_dict(), {"name": "old", "address": "NODE."}]
            self._write_json(registry, records)
            self.assertEqual(run_cleanup("node", workspace=directory, assume_yes=True), 1)
            self.assertEqual(json.loads(registry.read_bytes()), records)
            future = [*records, {"name": "future", "schema_version": 2}]
            self._write_json(registry, future)
            self.assertEqual(run_cleanup("old", workspace=directory, assume_yes=True), 1)
            self.assertEqual(json.loads(registry.read_bytes()), future)
            self._write_json(registry, records)
            self.assertEqual(run_cleanup("old", workspace=directory, assume_yes=True), 0)
            self.assertEqual(json.loads(registry.read_bytes()), records[:1])

    def test_unreadable_rewrite_preserves_registry_and_setups(self):
        with tempfile.TemporaryDirectory() as directory:
            setup = self._setup(directory)
            setup.write_text("broken")
            registry = Path(get_proxmox_hosts_path(directory))
            records = [ProxmoxHost("node", "192.0.2.1").to_dict(), {}]
            original = json.dumps(records, separators=(",", ":"))
            registry.write_text(original)
            with patch("lib.config_cleanup.DEFAULT_JSON_MAX_BYTES", len(original)):
                self.assertEqual(run_cleanup(workspace=directory, assume_yes=True), 1)
            self.assertEqual(registry.read_text(), original)
            self.assertEqual(setup.read_text(), "broken")

    def test_rechecks_all_sources_after_backup(self):
        from lib import config_cleanup

        with tempfile.TemporaryDirectory() as directory:
            setup = self._setup(directory)
            setup.write_text("broken")
            registry = Path(get_proxmox_hosts_path(directory))
            registry.write_text("[{},{}]")
            original_backup = config_cleanup._backup_files

            def backup(findings, workspace):
                self.assertEqual(len(findings), 2)
                path = original_backup(findings, workspace)
                setup.write_text("replacement")
                return path

            with patch.object(config_cleanup, "_backup_files", side_effect=backup):
                self.assertEqual(run_cleanup(workspace=directory, assume_yes=True), 1)
            self.assertEqual(setup.read_text(), "replacement")
            self.assertEqual(registry.read_text(), "[{},{}]")

    def test_parser_accepts_target_host_and_options(self) -> None:
        parser, _setup_parser, _patch_parser = basaltwater.create_basaltwater_parser()
        args = parser.parse_args(
            ["cleanup", "192.168.0.41", "--dry-run", "--yes"]
        )
        self.assertEqual(args.command, "cleanup")
        self.assertEqual(args.host, "192.168.0.41")
        self.assertTrue(args.dry_run)
        self.assertTrue(args.yes)
        root_workspace_args = parser.parse_args(
            ["--workspace", "/tmp/workspace", "cleanup", "192.168.0.41", "--dry-run"]
        )
        self.assertEqual(root_workspace_args.workspace, "/tmp/workspace")

    def test_targeted_cleanup_removes_only_obsolete_host_cache(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            setup_dir = workspace / "setups"
            setup_dir.mkdir()
            stale_path = setup_dir / "stale.json"
            valid_path = setup_dir / "valid.json"
            self._write_json(
                stale_path,
                {
                    "host": "192.168.0.41",
                    "system_type": "workstation_dev",
                    "args": {"username": "developer", "install_t3code": True},
                },
            )
            valid_config = SetupConfig(
                host="192.168.0.42",
                username="developer",
                system_type="server_lite",
            )
            self._write_json(
                valid_path,
                {
                    "host": valid_config.host,
                    "system_type": valid_config.system_type,
                    "args": valid_config.to_dict(),
                },
            )

            result = run_cleanup(
                "192.168.0.41",
                workspace=str(workspace),
                assume_yes=True,
            )

            self.assertEqual(result, 0)
            self.assertFalse(stale_path.exists())
            self.assertTrue(valid_path.exists())
            backup_files = [path for path in (workspace / "cleanup-backups").rglob('*') if path.is_file()]
            self.assertEqual(len(backup_files), 1)
            self.assertEqual(backup_files[0].name, stale_path.name)

    def test_cleanup_removes_invalid_proxmox_record_and_preserves_valid_record(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            registry_path = Path(get_proxmox_hosts_path(str(workspace)))
            self._write_json(
                registry_path,
                [
                    {"name": "old", "address": "10.0.0.10"},
                    {
                        "name": "pve1",
                        "address": "10.0.0.11",
                        "schema_version": 1,
                        "provider": "proxmox",
                    },
                ],
            )

            result = run_cleanup(
                workspace=str(workspace),
                include_setup_cache=False,
                include_proxmox_registry=True,
                assume_yes=True,
            )

            self.assertEqual(result, 0)
            records = json.loads(registry_path.read_text(encoding="utf-8"))
            self.assertEqual(len(records), 1)
            self.assertEqual(records[0]["name"], "pve1")
            backup_files = [path for path in (workspace / "cleanup-backups").rglob('*') if path.is_file()]
            self.assertEqual(len(backup_files), 1)
            self.assertEqual(backup_files[0].name, registry_path.name)

    def test_cleanup_refuses_changes_made_while_awaiting_confirmation(self):
        for category in ('setup', 'proxmox'):
            with self.subTest(category=category), tempfile.TemporaryDirectory() as directory:
                workspace = Path(directory)
                if category == 'setup':
                    path = workspace / 'setups' / 'stale.json'
                    path.parent.mkdir()
                    path.write_text('invalid')
                    config = SetupConfig(host='server', username='agent', system_type='server_lite')
                    replacement = {'host': config.host, 'system_type': config.system_type, 'args': config.to_dict()}
                else:
                    path = Path(get_proxmox_hosts_path(directory))
                    old = {'name': 'old', 'address': '10.0.0.1'}
                    valid = {'name': 'pve', 'address': '10.0.0.2', 'schema_version': 1, 'provider': 'proxmox'}
                    self._write_json(path, [old, valid])
                    replacement = [valid, old]

                def confirm(_prompt):
                    self._write_json(path, replacement)
                    return 'y'

                with patch('lib.config_cleanup.sys.stdin.isatty', return_value=True), \
                     patch('builtins.input', side_effect=confirm):
                    self.assertEqual(run_cleanup(workspace=directory), 1)
                self.assertEqual(json.loads(path.read_text()), replacement)
                self.assertFalse((workspace / 'cleanup-backups').exists())

    def test_backups_preserve_same_named_files_in_different_directories(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            registry = Path(get_proxmox_hosts_path(directory))
            setup = workspace / 'setups' / registry.name
            setup.parent.mkdir()
            setup.write_text('invalid setup')
            setup.chmod(0o644)
            registry.write_text('invalid registry')
            self.assertEqual(run_cleanup(workspace=directory, assume_yes=True), 0)
            backup = next((workspace / 'cleanup-backups').iterdir())
            self.assertEqual((backup / 'setups' / setup.name).read_text(), 'invalid setup')
            self.assertEqual((backup / 'setups' / setup.name).stat().st_mode & 0o777, 0o600)
            self.assertEqual((backup / registry.name).read_text(), 'invalid registry')

    def test_linked_backup_directory_cannot_redirect_cleanup(self):
        with tempfile.TemporaryDirectory() as directory, tempfile.TemporaryDirectory() as unrelated:
            workspace = Path(directory)
            setup = workspace / 'setups' / 'stale.json'
            setup.parent.mkdir()
            setup.write_text('invalid setup')
            os.symlink(unrelated, workspace / 'cleanup-backups')
            self.assertEqual(run_cleanup(workspace=directory, assume_yes=True), 1)
            self.assertTrue(setup.exists())
            self.assertEqual(list(Path(unrelated).iterdir()), [])

    def test_linked_cache_directory_cannot_redirect_cleanup(self):
        with tempfile.TemporaryDirectory() as directory, tempfile.TemporaryDirectory() as unrelated:
            workspace = Path(directory)
            external = Path(unrelated) / 'stale.json'
            external.write_text('invalid setup')
            os.symlink(unrelated, workspace / 'setups')
            self.assertEqual(run_cleanup(workspace=directory, assume_yes=True), 1)
            self.assertTrue(external.exists())
            self.assertFalse((workspace / 'cleanup-backups').exists())

    def test_registry_lock_is_held_through_backup_and_removal(self):
        from lib import config_cleanup
        from lib.concurrency import ResourceBusyError, resource_lock

        with tempfile.TemporaryDirectory() as directory:
            path = Path(get_proxmox_hosts_path(directory))
            path.write_text('invalid registry')
            original_backup = config_cleanup._backup_files

            def backup(findings, workspace):
                with self.assertRaises(ResourceBusyError):
                    with resource_lock('proxmox-hosts', str(path)):
                        pass
                return original_backup(findings, workspace)

            with patch('lib.config_cleanup._backup_files', side_effect=backup):
                self.assertEqual(run_cleanup(workspace=directory, assume_yes=True), 0)
            self.assertEqual(json.loads(path.read_text()), [])

    def test_dry_run_does_not_change_state_or_create_backup(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            setup_dir = workspace / "setups"
            setup_dir.mkdir()
            stale_path = setup_dir / "stale.json"
            self._write_json(
                stale_path,
                {
                    "host": "192.168.0.41",
                    "system_type": "workstation_dev",
                    "args": {"username": "developer", "install_t3code": True},
                },
            )

            result = run_cleanup(
                "192.168.0.41",
                workspace=str(workspace),
                dry_run=True,
            )

            self.assertEqual(result, 0)
            self.assertTrue(stale_path.exists())
            self.assertFalse((workspace / "cleanup-backups").exists())

    def test_noninteractive_cleanup_requires_confirmation_flag(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            setup_dir = workspace / "setups"
            setup_dir.mkdir()
            stale_path = setup_dir / "stale.json"
            self._write_json(
                stale_path,
                {
                    "host": "192.168.0.41",
                    "system_type": "workstation_dev",
                    "args": {"username": "developer", "install_t3code": True},
                },
            )

            with patch("lib.config_cleanup.sys.stdin.isatty", return_value=False):
                result = run_cleanup("192.168.0.41", workspace=str(workspace))

            self.assertEqual(result, 1)
            self.assertTrue(stale_path.exists())


if __name__ == "__main__":
    unittest.main()

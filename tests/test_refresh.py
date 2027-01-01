"""Debian refresh uses successful local state and a fresh upgraded runner."""

from __future__ import annotations

import argparse
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import replace
import io
import errno
import json
import os
from pathlib import Path
import signal
import shutil
import stat
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from lib import refresh
from lib.admin_status import JOB_ID_ENV
from lib.config import AGENT_TOOLS, SetupConfig
from lib.channel_manager import ChannelError
from lib.operation_state import OperationStateStore
from lib.plugin_registry import get_system_type_definition


class DebianRefreshTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        stack.enter_context(patch.dict(os.environ, {"BASALTWATER_REFRESH_WORKER": "1"}))
        self.state = self.root / "setup.json"
        self.setup_marker = self.root / "setup-operation.json"
        self.state.write_text("{}")
        self.state.chmod(0o600)
        stack.enter_context(patch.object(refresh, "SETUP_CONFIG_FILE", str(self.state)))
        stack.enter_context(patch.object(refresh, "STATE_DIR", str(self.root)))
        stack.enter_context(patch("lib.privilege_policy.protected_path"))
        stack.enter_context(patch.object(refresh, "is_cachyos", return_value=False))
        stack.enter_context(patch.object(refresh, "read_os_release", return_value={"ID": "debian"}))
        self.uid = stack.enter_context(patch.object(refresh.os, "geteuid", return_value=0))
        self.config = SetupConfig(host="localhost", username="human", system_type="server_lite",
                                  machine_type="hardware", install_node=True)
        self.saved = stack.enter_context(patch.object(refresh, "_debian_setup", return_value=self.config))
        stack.enter_context(patch.object(refresh, "managed_repository_path", return_value=str(self.root)))
        stack.enter_context(patch.object(refresh, "get_channel_info", return_value={"channel": "dev"}))
        stack.enter_context(patch.object(refresh, "maintenance_lock", side_effect=lambda **kwargs: nullcontext(True)))
        self.upgrade = stack.enter_context(patch.object(refresh, "upgrade_channel", return_value={
            "commit": "abcdef0123456789", "channel": "dev", "updated": True,
        }))
        self.run = stack.enter_context(patch.object(refresh, "run", return_value=subprocess.CompletedProcess([], 0)))
        self.receipt = stack.enter_context(patch.object(refresh, "write_refresh_source_metadata"))
        from lib.builds.coordinator import reject_active_legacy_worker
        self.worker_guard = stack.enter_context(patch(
            "lib.builds.coordinator.reject_active_legacy_worker",
            side_effect=lambda **kwargs: reject_active_legacy_worker(self.root, **kwargs),
        ))
        self.legacy_build_guard = stack.enter_context(patch("web.webhook_build_steps.reject_legacy_build_services"))
        self.runner_guard = stack.enter_context(patch("web.github_runner_steps.reject_active_legacy_runner"))
        stack.enter_context(patch.object(refresh, "_BUILD_TARGET_DIR", str(self.root / "etc/basaltwater/build-target")))

    def invoke(self, *, dry_run=False):
        return refresh.run_refresh_command(argparse.Namespace(dry_run=dry_run))

    def test_legacy_worker_blocks_refresh_before_source_or_setup_changes(self):
        unit = self.root / "etc/systemd/system/basaltwater-build-host.service"
        unit.parent.mkdir(parents=True)
        unit.write_text("old worker")
        with patch("lib.builds.coordinator.run", return_value=subprocess.CompletedProcess(
            [], 0, "LoadState=loaded\nActiveState=activating\n", "",
        )):
            self.assertEqual(self.invoke(), 1)
        self.upgrade.assert_not_called()
        self.receipt.assert_not_called()
        self.run.assert_not_called()

    def test_builder_refresh_quiesces_idle_legacy_worker_under_setup_ownership(self):
        from tests.test_build_host_setup import enrollment

        self.config.is_build_server = True
        self.config.build_host_enrollment = enrollment()
        events = []

        def observe(**kwargs):
            self.assertEqual(kwargs, {"stop_idle": True})
            competitor = OperationStateStore(str(self.setup_marker))
            self.addCleanup(competitor.close)
            with self.assertRaisesRegex(ValueError, "another process"):
                competitor.begin("target_setup", "server_lite", "applying")
            events.append("quiesced")

        self.worker_guard.side_effect = observe
        self.upgrade.side_effect = lambda repo: events.append("upgrade") or {
            "commit": "abcdef", "channel": "dev", "updated": True,
        }
        self.assertEqual(self.invoke(), 0)
        self.assertEqual(events, ["quiesced", "upgrade"])

        # An unfinished setup marker blocks before quiescing any legacy worker.
        events.clear()
        store = OperationStateStore(str(self.setup_marker))
        store.begin("target_setup", "server_lite", "applying")
        store.close()
        self.assertEqual(self.invoke(), 1)
        self.assertEqual(events, [])

    def test_refresh_enforces_retired_builds_legacy_runner_and_target_lease(self):
        self.legacy_build_guard.side_effect = ValueError("Retired build services")
        self.assertEqual(self.invoke(), 1)
        self.upgrade.assert_not_called()
        self.legacy_build_guard.side_effect = None

        self.config.enable_github_runner = True
        self.config.ci_repository = "owner/repo"
        self.config.ci_allowed_users = ["alice"]
        target_dir = self.root / "etc/basaltwater/build-target"
        target_dir.mkdir(parents=True)
        events = []

        def stop_runner(**kwargs):
            self.assertEqual(kwargs, {"stop_idle": True})
            events.append("quiesce-runner")

        @contextmanager
        def hold_lease(**kwargs):
            self.assertEqual(kwargs, {"installer": True})
            events.append("lease-enter")
            try:
                yield
            finally:
                events.append("lease-exit")

        self.runner_guard.side_effect = stop_runner
        self.upgrade.side_effect = lambda repo: events.append("upgrade") or {
            "commit": "abcdef", "channel": "dev", "updated": True,
        }
        with patch("lib.builds.target_maintenance.target_lease", side_effect=hold_lease):
            self.assertEqual(self.invoke(), 0)
        self.assertEqual(events, ["quiesce-runner", "lease-enter", "upgrade", "lease-exit"])

    def test_agent_probe_compat_alias_forwards_to_lib_agent_probe(self):
        import lib.agent.probe as current_probe
        import lib.agent_probe as compat_probe

        self.assertIs(compat_probe.run_probe, current_probe.run_probe)
        self.assertIs(compat_probe.ProbeResult, current_probe.ProbeResult)

    def test_upgrade_precedes_fresh_target_setup_and_private_arguments_are_removed(self):
        events = []
        self.upgrade.side_effect = lambda repo: events.append("upgrade") or {
            "commit": "abcdef", "channel": "dev", "updated": False,
        }
        self.receipt.side_effect = lambda repo: events.append("receipt")
        temporary_paths = []
        def execute(command, **kwargs):
            events.append("setup")
            self.assertEqual(command[:5], [refresh.sys.executable, "-I", "-B", str(self.root / "remote_setup.py"), "--args-file"])
            path = Path(command[5])
            temporary_paths.append(path)
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            arguments = json.loads(path.read_text())
            self.assertIn("--node", arguments)
            self.assertIn("--refresh-packages", arguments)
            self.assertEqual(arguments[arguments.index("--expected-setup-revision") + 1], refresh.saved_setup_revision())
            self.assertEqual(arguments[arguments.index("--system-type") + 1], "server_lite")
            self.assertTrue(kwargs["interactive"])
            self.assertFalse(kwargs["check"])
            self.assertIsNone(kwargs["timeout"])
            return subprocess.CompletedProcess(command, 19)
        self.run.side_effect = execute
        self.assertEqual(self.invoke(), 19)
        self.assertEqual(events, ["upgrade", "receipt", "setup"])
        self.assertFalse(temporary_paths[0].exists())

    def test_saved_setup_changed_before_ownership_stops_before_source_activation(self):
        def changed():
            self.state.write_text('{"panel_change": true}')
            return self.config
        self.saved.side_effect = changed
        self.assertEqual(self.invoke(), 1)
        self.upgrade.assert_not_called()
        self.run.assert_not_called()
        self.assertFalse(self.setup_marker.exists())

    def test_fresh_runner_rechecks_saved_setup_under_ownership_before_any_marker(self):
        import remote_setup

        def execute(command, **kwargs):
            arguments = json.loads(Path(command[3]).read_text())
            revision = arguments[arguments.index("--expected-setup-revision") + 1]
            self.state.write_text('{"panel_change": true}')
            with patch.object(remote_setup, "SETUP_CONFIG_FILE", str(self.state)), \
                    patch.object(remote_setup, "SETUP_OPERATION_FILE", str(self.setup_marker)), \
                    patch.object(remote_setup, "record_setup_activity") as activity:
                with self.assertRaisesRegex(ValueError, "changed during refresh"):
                    remote_setup._begin_setup_operation(self.config, expected_revision=revision)
                activity.assert_not_called()
            self.assertFalse(self.setup_marker.exists())
            self.assertEqual(json.loads(self.state.read_text()), {"panel_change": True})
            # A rejected handoff releases its claim without a recovery marker.
            with OperationStateStore(str(self.setup_marker)).ownership():
                pass
            return subprocess.CompletedProcess(command, 1)

        self.run.side_effect = execute
        self.assertEqual(self.invoke(), 1)
        self.upgrade.assert_called_once()

    def test_source_failure_never_runs_setup(self):
        self.upgrade.side_effect = ChannelError("dirty worktree")
        self.assertEqual(self.invoke(), 1)
        self.run.assert_not_called()

    def test_terminal_refresh_dispatches_before_source_activation(self):
        for environment in ({}, {"SSH_CONNECTION": "fixture"}, {"T3CODE_PORT": "3773"}):
            with self.subTest(environment=environment), patch.dict(os.environ, environment, clear=True), \
                    patch("lib.refresh_job.queue_refresh", return_value=0) as queue:
                self.assertEqual(self.invoke(), 0)
                queue.assert_called_once_with(str(self.root))
        self.upgrade.assert_not_called()
        self.run.assert_not_called()

    def test_existing_independent_admin_job_does_not_dispatch_a_nested_refresh(self):
        with patch.dict(os.environ, {JOB_ID_ENV: "a" * 32}, clear=True), \
                patch("lib.refresh_job.queue_refresh") as queue:
            self.assertEqual(self.invoke(), 0)
        queue.assert_not_called()
        self.upgrade.assert_called_once()

    def test_failed_dispatch_does_not_change_source(self):
        with patch.dict(os.environ, {}, clear=True), \
                patch("lib.refresh_job.queue_refresh", side_effect=RuntimeError("Cannot queue")):
            self.assertEqual(self.invoke(), 1)
        self.upgrade.assert_not_called()
        self.run.assert_not_called()

    def test_container_without_service_management_keeps_foreground_refresh(self):
        self.config.machine_type = "oci"
        with patch.dict(os.environ, {}, clear=True), patch("lib.refresh_job.queue_refresh") as queue:
            self.assertEqual(self.invoke(), 0)
        queue.assert_not_called()
        self.upgrade.assert_called_once()

    def test_managed_upgrade_reconciles_code_modes_before_setup_without_changing_data(self):
        def upgrade(repo):
            (self.root / "lib").mkdir(mode=0o700)
            (self.root / "lib/helper.py").write_text("source")
            (self.root / "lib/helper.py").chmod(0o600)
            (self.root / "pyproject.toml").write_text('[project]\nversion = "2.0.0rc1"\n')
            (self.root / "pyproject.toml").chmod(0o600)
            (self.root / ".git").mkdir(mode=0o700)
            return {"commit": "new", "channel": "dev"}
        self.upgrade.side_effect = upgrade
        def execute(command, **kwargs):
            self.assertEqual(stat.S_IMODE((self.root / "lib").stat().st_mode), 0o755)
            self.assertEqual(stat.S_IMODE((self.root / "lib/helper.py").stat().st_mode), 0o644)
            self.assertEqual(stat.S_IMODE((self.root / "pyproject.toml").stat().st_mode), 0o644)
            self.assertEqual(stat.S_IMODE((self.root / ".git").stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(self.state.stat().st_mode), 0o600)
            return subprocess.CompletedProcess(command, 0)
        self.run.side_effect = execute
        self.assertEqual(self.invoke(), 0)

    def test_dry_run_never_changes_source_or_invokes_target(self):
        with patch.object(refresh, "get_channel_info", return_value={"channel": "stable"}), \
                patch("sys.stdout", new_callable=io.StringIO) as output:
            self.assertEqual(self.invoke(dry_run=True), 0)
        self.assertIn("server_lite", output.getvalue())
        self.assertIn("stable", output.getvalue())
        self.assertIn("Saving machine state and setup configuration", output.getvalue())
        self.assertNotIn("Queuing T3 Code reload", output.getvalue())
        self.upgrade.assert_not_called()
        self.run.assert_not_called()
        self.receipt.assert_not_called()

    def test_standard_debian_profiles_replay_through_target_parser(self):
        for profile in ("control_plane", "workstation_dev", "agent_vm", "agent_workstation",
                        "agent_code_vm", "server_web", "server_proxmox"):
            with self.subTest(profile=profile):
                config = SetupConfig(host="localhost", username="human", system_type=profile,
                                     machine_type="hardware",
                                     agent_tools=["codex"] if profile.startswith("agent_") else [],
                                     git_access="read-write" if profile == "agent_code_vm" else "none")
                if config.enable_rdp:
                    config.rdp_existing_password = True
                self.saved.return_value = config
                with patch.object(refresh, "get_channel_info", return_value={"channel": "dev"}), \
                        patch("sys.stdout", new_callable=io.StringIO) as output:
                    self.assertEqual(self.invoke(dry_run=True), 0)
                if profile == "agent_code_vm":
                    self.assertIn("Queuing T3 Code reload", output.getvalue())
        self.upgrade.assert_not_called()
        self.run.assert_not_called()

    def test_setup_snapshot_dry_run_requires_no_channel_setup_or_download(self):
        with patch.object(refresh, "get_channel_info", return_value={
            "channel": "setup-snapshot", "installation_type": "setup-snapshot",
        }), patch.object(refresh.shutil, "which", return_value="/usr/bin/git"), \
                patch("sys.stdout", new_callable=io.StringIO) as output:
            self.assertEqual(self.invoke(dry_run=True), 0)
        self.assertIn("managed Git checkout", output.getvalue())
        self.assertIn("private backup", output.getvalue())
        self.run.assert_not_called()
        self.upgrade.assert_not_called()

    def test_missing_git_blocks_preview_dispatch_and_worker_before_download(self):
        with patch.object(refresh.shutil, "which", return_value=None), \
                patch.object(refresh, "_upgrade_snapshot") as download, \
                patch.object(refresh, "get_channel_info", return_value={"installation_type": "setup-snapshot"}), \
                patch("lib.refresh_job.queue_refresh") as queue:
            for dry_run, environment in ((True, {}), (False, {}), (False, {"BASALTWATER_REFRESH_WORKER": "1"})):
                with self.subTest(dry_run=dry_run, environment=environment), \
                        patch.dict(os.environ, environment, clear=True), \
                        patch("sys.stdout", new_callable=io.StringIO) as output:
                    self.assertEqual(self.invoke(dry_run=dry_run), 1)
                    self.assertIn("apt-get install", output.getvalue())
                    self.assertIn("git", output.getvalue())
                    self.assertNotIn("Would upgrade", output.getvalue())
        queue.assert_not_called()
        download.assert_not_called()
        self.upgrade.assert_not_called()
        self.run.assert_not_called()
        self.receipt.assert_not_called()

    def test_unresolved_source_activation_blocks_preview_and_dispatch(self):
        marker = self.root / refresh.SOURCE_ACTIVATION_MARKER_FILENAME
        with OperationStateStore(str(marker)).ownership() as store:
            record = store.begin("source_refresh", str(self.root), "activating_staged_source")
        before = marker.read_bytes()

        with patch.object(refresh, "_source_activation_marker", return_value=str(marker)), \
                patch.dict(os.environ, {}, clear=True), patch("lib.refresh_job.queue_refresh") as queue:
            for dry_run in (True, False):
                with self.subTest(dry_run=dry_run), patch("sys.stdout", new_callable=io.StringIO) as output:
                    self.assertEqual(self.invoke(dry_run=dry_run), 1)
                    self.assertIn(record.operation_id, output.getvalue())
                    self.assertNotIn("Would upgrade", output.getvalue())

        queue.assert_not_called()
        self.upgrade.assert_not_called()
        self.run.assert_not_called()
        self.assertEqual(marker.read_bytes(), before)

    def test_snapshot_is_upgraded_before_replaying_setup(self):
        with patch.object(refresh, "get_channel_info", return_value={
            "installation_type": "setup-snapshot", "branch": "main",
        }), patch.object(refresh, "_upgrade_snapshot", return_value={
            "commit": "abcdef", "channel": "dev",
        }) as snapshot:
            self.assertEqual(self.invoke(), 0)
        snapshot.assert_called_once_with(str(self.root), "dev")
        self.upgrade.assert_not_called()
        self.run.assert_called_once()

    def test_busy_setup_blocks_source_mutation_and_target_runner(self):
        with patch.object(refresh, "maintenance_lock", side_effect=lambda **kwargs: nullcontext(False)):
            self.assertEqual(self.invoke(), 1)
        self.upgrade.assert_not_called()
        self.run.assert_not_called()

    def test_source_upgrade_excludes_target_setup_until_fresh_runner_claim(self):
        def upgrade(repository):
            competitor = OperationStateStore(str(self.setup_marker))
            self.addCleanup(competitor.close)
            with self.assertRaisesRegex(ValueError, "another process"):
                competitor.begin("target_setup", "server_lite", "applying")
            return {"commit": "new", "channel": "dev"}

        def execute(command, **kwargs):
            runner = OperationStateStore(str(self.setup_marker))
            record = runner.begin("target_setup", "server_lite", "applying")
            runner.complete(record.operation_id)
            return subprocess.CompletedProcess(command, 0)

        self.upgrade.side_effect = upgrade
        self.run.side_effect = execute
        self.assertEqual(self.invoke(), 0)
        self.receipt.assert_called_once()

    def test_live_setup_owner_without_published_marker_blocks_refresh(self):
        with OperationStateStore(str(self.setup_marker)).ownership():
            self.assertEqual(self.invoke(), 1)
        self.upgrade.assert_not_called()
        self.receipt.assert_not_called()
        self.run.assert_not_called()

    def test_setup_interrupted_after_preflight_still_blocks_activation(self):
        @contextmanager
        def acquire(**kwargs):
            with OperationStateStore(str(self.setup_marker)).ownership() as store:
                store.begin("target_setup", "server_lite", "applying")
            yield True

        with patch.object(refresh, "maintenance_lock", side_effect=acquire):
            self.assertEqual(self.invoke(), 1)
        self.assertTrue(self.setup_marker.exists())
        self.upgrade.assert_not_called()
        self.receipt.assert_not_called()
        self.run.assert_not_called()

    def test_in_progress_setup_marker_blocks_source_upgrade_and_preserves_job_evidence(self):
        store = OperationStateStore(str(self.setup_marker))
        record = store.begin("target_setup", "server_lite", "applying", context={
            "machine_type": "hardware", "system_type": "server_lite", "username": "human",
            "maintenance_job_id": "a" * 32, "setup_stage": "steps", "step_index": 2,
        })
        store.close()
        before = self.setup_marker.read_bytes()

        with patch.dict(os.environ, {}, clear=True), patch("lib.refresh_job.queue_refresh") as queue:
            self.assertEqual(self.invoke(), 1)
            queue.assert_not_called()

        for dry_run in (True, False):
            with self.subTest(dry_run=dry_run), patch("sys.stdout", new_callable=io.StringIO) as output:
                self.assertEqual(self.invoke(dry_run=dry_run), 1)
                self.assertIn("an interrupted target setup", output.getvalue())
                self.assertNotIn("Would upgrade", output.getvalue())

        self.upgrade.assert_not_called()
        self.receipt.assert_not_called()
        self.run.assert_not_called()
        self.assertEqual(self.setup_marker.read_bytes(), before)
        self.assertEqual(OperationStateStore(str(self.setup_marker)).load(), record)

    def test_matching_recovery_required_setup_marker_can_still_replay_idempotent_setup(self):
        store = OperationStateStore(str(self.setup_marker))
        record = store.begin("target_setup", "server_lite", "applying", context={
            "machine_type": "hardware", "system_type": "server_lite", "username": "human",
            "maintenance_job_id": "a" * 32, "setup_stage": "steps", "step_index": 2,
        })
        recovered = store.transition(
            record.operation_id, "recovery", status="recovery_required", expected_record=record,
        )
        store.close()
        before = self.setup_marker.read_bytes()

        self.assertEqual(self.invoke(dry_run=True), 0)
        self.upgrade.assert_not_called()
        self.receipt.assert_not_called()
        self.run.assert_not_called()
        self.assertEqual(self.invoke(), 0)

        self.upgrade.assert_called_once()
        self.receipt.assert_called_once()
        self.run.assert_called_once()
        self.assertEqual(OperationStateStore(str(self.setup_marker)).load(), recovered)
        self.assertEqual(self.setup_marker.read_bytes(), before)

    def test_recovery_lookup_errors_stop_before_source_or_receipt_changes(self):
        activation_marker = self.root.parent / refresh.SOURCE_ACTIVATION_MARKER_FILENAME
        real_lstat = os.lstat
        for marker in (activation_marker, self.setup_marker):
            for target in (str(marker), str(marker) + ".lock"):
                def lookup(path, *args, **kwargs):
                    if path == target:
                        raise OSError(errno.EIO, "injected lookup failure")
                    return real_lstat(path, *args, **kwargs)
                with self.subTest(target=target), patch.object(refresh.os, "lstat", side_effect=lookup):
                    self.assertEqual(self.invoke(), 1)
                self.upgrade.assert_not_called()
                self.receipt.assert_not_called()
                self.run.assert_not_called()

    def test_snapshot_branch_selection_is_validated(self):
        for branch, expected in ((None, "dev"), ("main", "dev"), ("feature/test", "branch-feature/test")):
            self.assertEqual(refresh._refresh_channel({"installation_type": "setup-snapshot", "branch": branch}), expected)
        with self.assertRaises(ValueError):
            refresh._refresh_channel({"installation_type": "setup-snapshot", "branch": "--bad;command"})

    def test_non_root_and_missing_state_stop_before_upgrade(self):
        self.uid.return_value = 1000
        self.assertEqual(self.invoke(), 1)
        self.uid.return_value = 0
        self.state.unlink()
        self.assertEqual(self.invoke(), 1)
        self.saved.assert_not_called()
        self.upgrade.assert_not_called()
        self.run.assert_not_called()

    def test_unsupported_distribution_is_not_treated_as_debian(self):
        with patch.object(refresh, "read_os_release", return_value={"ID": "fedora"}):
            self.assertEqual(self.invoke(), 1)
        self.saved.assert_not_called()
        self.upgrade.assert_not_called()


class SnapshotActivationTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.source = self.root / "basaltwater"
        self.source.mkdir()
        (self.source / "basaltwater.py").write_text("old source")
        (self.source / refresh.INSTALLATION_METADATA_FILENAME).write_text("{}")
        self.state = self.root / "durable-state"
        self.state.mkdir()
        (self.state / "setup.json").write_text("saved options")
        (self.source / "state").symlink_to(self.state, target_is_directory=True)
        (self.source / "deployments").mkdir()
        (self.source / "deployments/app").write_text("application data")
        self.enterContext(patch("lib.privilege_policy.protected_path"))
        self.run = self.enterContext(patch.object(refresh, "run", side_effect=self.clone))
        self.enterContext(patch.object(refresh, "switch_channel", side_effect=self.switch_channel))

    def clone(self, command, **kwargs):
        staged = Path(command[-1])
        staged.mkdir(mode=0o755)
        # Reproduce the Git template and permissions from the trusted clone.
        for relative in (".git", ".git/info"):
            directory = staged / relative
            directory.mkdir()
            directory.chmod(0o755)
        exclude = staged / ".git/info/exclude"
        exclude.touch(mode=0o644)
        exclude.chmod(0o644)
        (staged / "basaltwater.py").write_text("new source")
        return subprocess.CompletedProcess(command, 0)

    def switch_channel(self, staged, channel, *, fresh_clone):
        self.assertTrue(fresh_clone)
        self.assertTrue((Path(staged) / refresh.SYSTEM_INSTALL_MARKER).is_file())
        refresh.write_text_atomic(os.path.join(staged, ".basaltwater/channel.json"), "{}", mode=0o644)
        return {"commit": "new", "channel": channel}

    def test_activation_preserves_state_link_deployments_and_previous_source(self):
        state_inode = os.lstat(self.source / "state").st_ino
        deployments_inode = os.stat(self.source / "deployments").st_ino
        deployment_inode = os.stat(self.source / "deployments/app").st_ino
        refresh._upgrade_snapshot(str(self.source), "dev")
        self.assertEqual((self.source / "basaltwater.py").read_text(), "new source")
        self.assertTrue((self.source / "state").is_symlink())
        self.assertEqual(os.lstat(self.source / "state").st_ino, state_inode)
        self.assertEqual((self.source / "state/setup.json").read_text(), "saved options")
        self.assertEqual((self.source / "deployments/app").read_text(), "application data")
        self.assertEqual(os.stat(self.source / "deployments").st_ino, deployments_inode)
        self.assertEqual(os.stat(self.source / "deployments/app").st_ino, deployment_inode)
        backup, = self.root.glob(".basaltwater-before-refresh-*")
        self.assertEqual((backup / "basaltwater.py").read_text(), "old source")
        self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o700)
        exclusions = (self.source / ".git/info/exclude").read_text().splitlines()
        self.assertIn("/deployments", exclusions)
        self.assertIn("/github_runner_payload", exclusions)
        command = self.run.call_args.args[0]
        self.assertEqual(command[-5:-1], ["clone", "--no-checkout", "--", refresh.OFFICIAL_SOURCE_URL])
        self.assertEqual(command[:2], ["env", "-i"])
        self.assertIn("http.followRedirects=false", command)
        self.assertFalse((self.root / refresh.SOURCE_ACTIVATION_MARKER_FILENAME).exists())
        result = json.loads((self.root / (refresh.SOURCE_ACTIVATION_MARKER_FILENAME + ".last.json")).read_text())
        self.assertEqual(result["outcome"], "succeeded")

    def test_snapshot_clone_uses_private_github_config_and_removes_it(self):
        from lib.github_api import GitHubCredential

        credential = GitHubCredential("setup account's gh login", "fictional-refresh-token")
        configs = []

        def clone(command, **kwargs):
            config = Path(next(word.split("=", 1)[1] for word in command if word.startswith("GIT_CONFIG_GLOBAL=")))
            configs.append(config)
            self.assertEqual(stat.S_IMODE(config.stat().st_mode), 0o600)
            self.assertIn(credential.basic(), config.read_text())
            self.assertNotIn(credential.basic(), repr(command))
            return self.clone(command, **kwargs)

        self.run.side_effect = clone
        with patch("lib.github_api.resolve_github_credential", return_value=credential):
            refresh._upgrade_snapshot(str(self.source), "dev")
        self.assertEqual(len(configs), 1)
        self.assertFalse(configs[0].exists())

    def test_activated_state_symlink_leaves_a_real_git_checkout_clean(self):
        environment = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        environment.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        def git(root, *arguments):
            return subprocess.run(["git", "-C", str(root), *arguments], check=True,
                                  capture_output=True, text=True, env=environment, umask=0o022)
        def clone(command, **kwargs):
            staged = Path(command[-1])
            staged.mkdir()
            git(staged, "init", "--initial-branch=main")
            (staged / "basaltwater.py").write_text("new source")
            (staged / ".gitignore").write_bytes((Path(__file__).parents[1] / ".gitignore").read_bytes())
            git(staged, "add", ".gitignore", "basaltwater.py")
            git(staged, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                "commit", "-m", "fixture")
            return subprocess.CompletedProcess(command, 0)
        self.run.side_effect = clone
        refresh._upgrade_snapshot(str(self.source), "dev")
        self.assertTrue((self.source / "state").is_symlink())
        self.assertEqual(git(self.source, "status", "--porcelain", "--untracked-files=all").stdout, "")

    def test_download_failure_preserves_installed_snapshot(self):
        self.run.side_effect = None
        self.run.return_value = subprocess.CompletedProcess([], 1)
        with self.assertRaisesRegex(RuntimeError, "unchanged"):
            refresh._upgrade_snapshot(str(self.source), "dev")
        self.assertEqual((self.source / "basaltwater.py").read_text(), "old source")
        self.assertEqual((self.source / "deployments/app").read_text(), "application data")

    def test_private_job_umask_keeps_code_readable_and_retained_state_private(self):
        self.state.chmod(0o700)
        (self.state / "setup.json").chmod(0o600)
        def private_clone(command, **kwargs):
            result = self.clone(command, **kwargs)
            staged = Path(command[-1])
            (staged / "lib").mkdir()
            (staged / "lib/helper.py").write_text("source")
            (staged / "basaltwater.py").chmod(0o700)
            return result
        self.run.side_effect = private_clone
        previous_umask = os.umask(0o077)
        try:
            refresh._upgrade_snapshot(str(self.source), "dev")
        finally:
            os.umask(previous_umask)
        for relative, mode in (("lib", 0o755), ("lib/helper.py", 0o644),
                               ("basaltwater.py", 0o755), (".git", 0o755),
                               (".basaltwater", 0o755), (".basaltwater/channel.json", 0o644),
                               (refresh.SYSTEM_INSTALL_MARKER, 0o600)):
            self.assertEqual(stat.S_IMODE((self.source / relative).stat().st_mode), mode, relative)
        self.assertEqual(stat.S_IMODE(self.state.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((self.state / "setup.json").stat().st_mode), 0o600)

    def test_linked_downloaded_source_is_rejected_before_activation(self):
        for directory in (False, True):
            with self.subTest(directory=directory):
                def linked_clone(command, **kwargs):
                    result = self.clone(command, **kwargs)
                    (Path(command[-1]) / "linked").symlink_to(self.state if directory else self.state / "setup.json")
                    return result
                self.run.side_effect = linked_clone
                with self.assertRaisesRegex(ValueError, "regular files and directories"):
                    refresh._upgrade_snapshot(str(self.source), "dev")
                self.assertEqual((self.source / "basaltwater.py").read_text(), "old source")
                self.assertEqual((self.source / "state/setup.json").read_text(), "saved options")

    def test_activation_failure_restores_snapshot_and_runtime_data(self):
        state_inode = os.lstat(self.source / "state").st_ino
        deployments_inode = os.stat(self.source / "deployments").st_ino
        deployment_inode = os.stat(self.source / "deployments/app").st_ino
        rename = os.rename
        for phase, after_rename in (("publish", False), ("displace", True), ("move_data", True), ("publish", True)):
            with self.subTest(phase=phase, after_rename=after_rename):
                def fail_activation(source, destination):
                    selected = {
                        "displace": source == str(self.source),
                        "move_data": str(destination).endswith("/source/deployments"),
                        "publish": str(source).endswith("/source") and destination == str(self.source),
                    }[phase]
                    if not selected or after_rename:
                        rename(source, destination)
                    if selected:
                        raise OSError("activation failed")

                with patch.object(refresh.os, "rename", side_effect=fail_activation):
                    with self.assertRaisesRegex(OSError, "activation failed"):
                        refresh._upgrade_snapshot(str(self.source), "dev")
                self.assertEqual((self.source / "basaltwater.py").read_text(), "old source")
                self.assertEqual((self.source / "state/setup.json").read_text(), "saved options")
                self.assertEqual((self.source / "deployments/app").read_text(), "application data")
                self.assertEqual(os.lstat(self.source / "state").st_ino, state_inode)
                self.assertEqual(os.stat(self.source / "deployments").st_ino, deployments_inode)
                self.assertEqual(os.stat(self.source / "deployments/app").st_ino, deployment_inode)
                result = json.loads((self.root / (refresh.SOURCE_ACTIVATION_MARKER_FILENAME + ".last.json")).read_text())
                self.assertEqual(result["outcome"], "rolled_back")

    def test_failed_recovery_retains_every_copy_for_operator_repair(self):
        rename = os.rename
        def fail_activation_and_recovery(source, destination):
            if str(source).endswith("/source") and destination == str(self.source):
                raise OSError("activation failed")
            if "/source/" in str(source):
                raise OSError("recovery failed")
            rename(source, destination)
        with patch.object(refresh.os, "rename", side_effect=fail_activation_and_recovery):
            with self.assertRaisesRegex(RuntimeError, "recovery needs review"):
                refresh._upgrade_snapshot(str(self.source), "dev")
        staged, = self.root.glob(".basaltwater-refresh-*/source")
        self.assertEqual((staged / "deployments/app").read_text(), "application data")
        self.assertEqual((staged / "state/setup.json").read_text(), "saved options")
        backup, = self.root.glob(".basaltwater-before-refresh-*")
        self.assertEqual((backup / "basaltwater.py").read_text(), "old source")
        marker = self.root / refresh.SOURCE_ACTIVATION_MARKER_FILENAME
        record = OperationStateStore(str(marker)).load()
        self.assertIsNotNone(record)
        self.assertEqual(record.status, "recovery_required")
        self.assertEqual(record.context["repository_path"], str(self.source))
        self.assertEqual(record.context["backup_path"], str(backup))
        self.assertEqual(record.context["staged_path"], str(staged))

    def test_interrupt_after_a_completed_rename_retains_marker_and_runtime_data(self):
        real_rename = os.rename
        for target in ("source", "deployments", "state"):
            for interruption in (KeyboardInterrupt, SystemExit):
                with self.subTest(target=target, interruption=interruption):
                    def interrupt_after_move(source, destination):
                        real_rename(source, destination)
                        if target == "source" and source == str(self.source):
                            raise interruption("interrupted after rename")
                        if target != "source" and str(destination).endswith("/source/" + target):
                            raise interruption("interrupted after rename")
                    with patch.object(refresh.os, "rename", side_effect=interrupt_after_move):
                        with self.assertRaises(interruption):
                            refresh._upgrade_snapshot(str(self.source), "dev")
                    marker = self.root / refresh.SOURCE_ACTIVATION_MARKER_FILENAME
                    store = OperationStateStore(str(marker))
                    record = store.load()
                    self.assertIsNotNone(record)
                    backup = Path(record.context["backup_path"])
                    staged = Path(record.context["staged_path"])
                    self.assertEqual((backup / "basaltwater.py").read_text(), "old source")
                    self.assertEqual((staged / "basaltwater.py").read_text(), "new source")
                    for name, content in (("deployments/app", "application data"),
                                          ("state/setup.json", "saved options")):
                        copies = [root / name for root in (backup, staged) if (root / name).exists()]
                        self.assertEqual(len(copies), 1)
                        self.assertEqual(copies[0].read_text(), content)
                    # Reconcile this inspected fixture before the next subtest.
                    for name in record.context["runtime_data_names"]:
                        if os.path.lexists(staged / name):
                            real_rename(staged / name, backup / name)
                    real_rename(backup, self.source)
                    store.complete(record.operation_id, outcome="rolled_back")
                    shutil.rmtree(record.context["temporary_path"])

    def test_sigkill_after_first_rename_leaves_exact_activation_paths_for_recovery(self):
        script = """
import os
import signal
import sys
from pathlib import Path
from types import SimpleNamespace
from lib import refresh
from lib.operation_state import OperationStateStore
import lib.privilege_policy

root = Path(sys.argv[1])
repository = root / "basaltwater"
lib.privilege_policy.protected_path = lambda *args, **kwargs: None

def clone(command, **kwargs):
    staged = Path(command[-1])
    staged.mkdir(mode=0o755)
    (staged / ".git").mkdir(mode=0o755)
    (staged / ".git/info").mkdir(mode=0o755)
    (staged / ".git/info/exclude").touch(mode=0o644)
    (staged / "basaltwater.py").write_text("new source")
    return SimpleNamespace(returncode=0)

refresh.run = clone
refresh.switch_channel = lambda staged, channel, **options: {"commit": "new", "channel": channel}
real_rename = os.rename

def rename_then_kill(source, destination):
    real_rename(source, destination)
    if source == str(repository) and str(destination).startswith(str(root / ".basaltwater-before-refresh-")):
        marker = root / refresh.SOURCE_ACTIVATION_MARKER_FILENAME
        if OperationStateStore(str(marker)).load() is None:
            os._exit(91)
        print("first rename completed with durable marker", flush=True)
        os.kill(os.getpid(), signal.SIGKILL)

os.rename = rename_then_kill
refresh._upgrade_snapshot(str(repository), "dev")
"""
        completed = subprocess.run(
            [refresh.sys.executable, "-c", script, str(self.root)],
            cwd=Path(__file__).parents[1], capture_output=True, text=True, check=False,
        )

        self.assertEqual(completed.returncode, -signal.SIGKILL, completed.stderr)
        self.assertIn("first rename completed with durable marker", completed.stdout)
        self.assertFalse(self.source.exists())
        marker = self.root / refresh.SOURCE_ACTIVATION_MARKER_FILENAME
        record = OperationStateStore(str(marker)).load()
        self.assertIsNotNone(record)
        self.assertEqual(record.status, "in_progress")
        self.assertEqual(stat.S_IMODE(marker.stat().st_mode), 0o600)
        backup = Path(record.context["backup_path"])
        staged = Path(record.context["staged_path"])
        self.assertEqual(Path(record.context["repository_path"]), self.source)
        self.assertTrue(Path(record.context["temporary_path"]).is_dir())
        self.assertEqual(record.context["runtime_data_names"], ["deployments", "state"])
        self.assertEqual((backup / "basaltwater.py").read_text(), "old source")
        self.assertEqual((backup / "deployments/app").read_text(), "application data")
        self.assertEqual((staged / "basaltwater.py").read_text(), "new source")

        with patch.object(refresh, "run") as clone, self.assertRaisesRegex(
            RuntimeError, "Unresolved Basaltwater source activation",
        ):
            refresh._upgrade_snapshot(str(self.source), "dev")
        clone.assert_not_called()

    def test_source_data_conflict_stops_before_renaming_installation(self):
        def conflicting_clone(command, **kwargs):
            result = self.clone(command, **kwargs)
            (Path(command[-1]) / "deployments").mkdir()
            return result
        self.run.side_effect = conflicting_clone
        with self.assertRaisesRegex(ValueError, "conflicts"):
            refresh._upgrade_snapshot(str(self.source), "dev")
        self.assertEqual((self.source / "basaltwater.py").read_text(), "old source")
        self.assertEqual((self.source / "deployments/app").read_text(), "application data")


class DebianSavedStateTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.path = self.root / "setup.json"
        stack.enter_context(patch.object(refresh, "SETUP_CONFIG_FILE", str(self.path)))
        stack.enter_context(patch.object(refresh.os, "geteuid", return_value=os.getuid()))

    def save(self, **values):
        config = SetupConfig(host="localhost", username="human", system_type="server_lite",
                             machine_type="hardware", **values)
        data = config.to_dict()
        data["system_type"] = config.system_type
        self.path.write_text(json.dumps(data))
        self.path.chmod(0o600)

    def test_existing_target_state_is_reused_without_rewriting_it(self):
        self.save(install_node=True, install_python=True, agent_repos=["https://github.com/example/project.git"])
        before = self.path.read_bytes()
        config = refresh._debian_setup()
        self.assertTrue(config.install_node)
        self.assertTrue(config.install_python)
        self.assertEqual(config.agent_repos, ["https://github.com/example/project.git"])
        self.assertEqual(self.path.read_bytes(), before)

    def test_approval_origin_survives_target_serialization_and_fresh_setup_parsing(self):
        from lib.arg_parser import create_setup_argument_parser
        from remote_setup import config_from_remote_args

        config = SetupConfig(host="localhost", username="human", system_type="agent_vm",
                             machine_type="vm", privilege_broker_port=9444)
        data = config.to_dict()
        data["system_type"] = config.system_type
        self.path.write_text(json.dumps(data))
        self.path.chmod(0o600)
        before = self.path.read_bytes()
        for origin, expected in (("https://192.0.2.12:9444", "192.0.2.12"),
                                 ("https://vm.example:9444", "vm.example")):
            with self.subTest(origin=origin), \
                    patch("lib.privilege_policy.load_policy", return_value={"origin": origin, "requester_uid": 1000}), \
                    patch.object(refresh.pwd, "getpwnam", return_value=SimpleNamespace(pw_uid=1000)):
                restored = refresh._debian_setup()
            parser = create_setup_argument_parser("Refresh", for_remote=True, allow_steps=True)
            arguments = refresh.shlex.split(" ".join(restored.to_remote_args()))
            parsed = config_from_remote_args(parser.parse_args(arguments))
            self.assertEqual(parsed.privilege_broker_host, expected)
        self.assertEqual(self.path.read_bytes(), before)
        for policy in ({"origin": "https://vm.example:9445", "requester_uid": 1000},
                       {"origin": "https://vm.example:9444", "requester_uid": 1001}):
            with self.subTest(policy=policy), patch("lib.privilege_policy.load_policy", return_value=policy), \
                    patch.object(refresh.pwd, "getpwnam", return_value=SimpleNamespace(pw_uid=1000)), \
                    self.assertRaisesRegex(ValueError, "different port or requester"):
                refresh._debian_setup()

    def test_saved_agents_survive_new_profile_defaults_and_target_reparse(self):
        from lib.arg_parser import create_setup_argument_parser
        from remote_setup import config_from_remote_args

        definition = get_system_type_definition("server_lite")
        for selected in ([], ["gh"], ["gh", "codex"]):
            with self.subTest(selected=selected):
                self.save(agent_tools=selected)
                before = self.path.read_bytes()
                for defaults in (tuple(AGENT_TOOLS), ()):
                    with patch("lib.config.get_system_type_definition", return_value=replace(
                        definition, default_agent_tools=defaults,
                    )):
                        config = refresh._debian_setup()
                        self.assertEqual(config.selected_agent_tools(), selected)
                        parser = create_setup_argument_parser("Refresh", for_remote=True, allow_steps=True)
                        arguments = refresh.shlex.split(" ".join(config.to_remote_args()))
                        restored = config_from_remote_args(parser.parse_args(arguments))
                        self.assertEqual(restored.selected_agent_tools(), selected)
                self.assertEqual(self.path.read_bytes(), before)

    def test_invalid_saved_agent_exclusions_are_not_discarded(self):
        self.save()
        data = json.loads(self.path.read_text())
        data["agent_tools_removed"] = ["unknown-provider"]
        self.path.write_text(json.dumps(data))
        with self.assertRaisesRegex(ValueError, "Unsupported removed agent tool"):
            refresh._debian_setup()

    def test_legacy_state_without_agent_selection_retains_profile_defaults(self):
        self.save()
        data = json.loads(self.path.read_text())
        del data["agent_tools"]
        self.path.write_text(json.dumps(data))
        definition = get_system_type_definition("server_lite")
        with patch("lib.config.get_system_type_definition", return_value=replace(
            definition, default_agent_tools=("gh", "codex"),
        )):
            self.assertEqual(refresh._debian_setup().selected_agent_tools(), ["gh", "codex"])

    def test_transient_credentials_and_destructive_one_shot_flags_are_not_replayed(self):
        self.save()
        data = json.loads(self.path.read_text())
        data.update(password="fixture-secret", share_credentials=[["human", "fixture-secret"]],
                    swap_initialize=True, activate_network=True, copy_agent_keys=True,
                    agent_payload=True, git_auth_token="fixture-secret")
        self.path.write_text(json.dumps(data))
        before = self.path.read_bytes()
        config = refresh._debian_setup()
        self.assertIsNone(config.password)
        self.assertIsNone(config.share_credentials)
        self.assertFalse(config.swap_initialize)
        self.assertFalse(config.activate_network)
        self.assertFalse(config.copy_agent_keys)
        self.assertFalse(config.agent_payload)
        self.assertNotIn("fixture-secret", " ".join(config.to_remote_args()))
        self.assertEqual(self.path.read_bytes(), before)

    def test_public_symlinked_and_corrupt_records_are_rejected(self):
        self.save()
        self.path.chmod(0o644)
        with self.assertRaisesRegex(ValueError, "private root-owned"):
            refresh._debian_setup()
        self.path.unlink()
        target = self.root / "personal.json"
        target.write_text("keep")
        self.path.symlink_to(target)
        with self.assertRaisesRegex(ValueError, "private root-owned"):
            refresh._debian_setup()
        self.assertEqual(target.read_text(), "keep")
        self.path.unlink()
        self.path.write_text("{")
        self.path.chmod(0o600)
        with self.assertRaises(ValueError):
            refresh._debian_setup()


class IndependentRefreshJobTests(unittest.TestCase):
    def test_dispatch_uses_a_private_log_and_service_owned_stdio(self):
        from lib import refresh_job

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "basaltwater.py").write_text("# fixture\n")
            logs = root / "logs"
            with patch.object(refresh_job, "LOG_DIRECTORY", str(logs)), \
                    patch.object(refresh_job, "run", return_value=SimpleNamespace(returncode=0)) as run, \
                    patch("sys.stdout", new_callable=io.StringIO) as output:
                self.assertEqual(refresh_job.queue_refresh(str(root)), 0)
            command = run.call_args.args[0]
            self.assertEqual(command[-5:], [refresh_job.sys.executable, "-I", "-B", str(root / "basaltwater.py"), "refresh"])
            self.assertIn("--property=StandardInput=null", command)
            self.assertIn("--property=StandardError=inherit", command)
            log = next(logs.iterdir())
            self.assertIn("--property=StandardOutput=append:" + str(log), command)
            self.assertEqual(stat.S_IMODE(logs.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(log.stat().st_mode), 0o600)
            self.assertIn("dispatch only", output.getvalue())

    def test_dispatch_failure_is_reported_and_unsafe_log_directory_is_preserved(self):
        from lib import refresh_job

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "basaltwater.py").touch()
            logs = root / "logs"
            with patch.object(refresh_job, "LOG_DIRECTORY", str(logs)), \
                    patch.object(refresh_job, "run", return_value=SimpleNamespace(returncode=1)) as run, \
                    patch("sys.stdout", new_callable=io.StringIO) as output:
                with self.assertRaisesRegex(RuntimeError, "Inspect the job before retrying"):
                    refresh_job.queue_refresh(str(root))
                log, = logs.iterdir()
                self.assertIn(str(log), output.getvalue())
                self.assertIn(f"systemctl show basaltwater-refresh-{log.stem}.service", output.getvalue())
                self.assertNotIn("Refresh queued", output.getvalue())
                output.truncate(0)
                output.seek(0)
                run.side_effect = TimeoutError()
                with self.assertRaises(TimeoutError):
                    refresh_job.queue_refresh(str(root))
                new_log, = set(logs.iterdir()) - {log}
                self.assertIn(str(new_log), output.getvalue())
                self.assertIn(f"systemctl show basaltwater-refresh-{new_log.stem}.service", output.getvalue())
                self.assertNotIn("Refresh queued", output.getvalue())
                logs.chmod(0o755)
                run.reset_mock()
                with self.assertRaisesRegex(ValueError, "private directory"):
                    refresh_job.queue_refresh(str(root))
                run.assert_not_called()
                self.assertEqual(stat.S_IMODE(logs.stat().st_mode), 0o755)


class DebianT3CompletionTests(unittest.TestCase):
    def setUp(self):
        from common import t3code_completion as completion

        self.completion = completion
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.request = self.root / "request.json"
        stack.enter_context(patch.object(completion, "REQUEST_FILE", str(self.request)))
        stack.enter_context(patch.object(completion, "STATE_DIR", str(self.root)))
        stack.enter_context(patch.object(completion, "is_dry_run", return_value=False))
        stack.enter_context(patch.object(completion, "can_manage_system_services", return_value=True))
        self.setup_revision = stack.enter_context(patch.object(completion, "saved_setup_revision", return_value="a" * 64))
        self.run = stack.enter_context(patch.object(completion, "run", return_value=SimpleNamespace(returncode=0)))
        stack.enter_context(patch.object(completion, "maintenance_lock", side_effect=lambda: nullcontext(True)))
        self.wait_for_setup = completion._wait_for_setup
        stack.enter_context(patch.object(completion, "_wait_for_setup"))
        self.config = SetupConfig(host="localhost", username="human", system_type="server_lite",
                                  machine_type="vm", web_interfaces=["t3code"], agent_tools=["codex"])
        self.service = stack.enter_context(patch("common.t3code_steps._user_systemctl",
                                               return_value=SimpleNamespace(returncode=0, stdout="", stderr="")))
        self.restart = stack.enter_context(patch("common.t3code_steps.run", return_value=SimpleNamespace(returncode=0)))
        self.active_binary = stack.enter_context(patch("common.t3code_steps._active_t3_binary", return_value=None))
        self.invocation = stack.enter_context(patch("common.t3code_steps._t3_service_invocation"))
        self.ready = stack.enter_context(patch("common.t3code_steps._wait_for_t3_service"))
        self.account = SimpleNamespace(pw_uid=1000, pw_dir="/home/human")
        stack.enter_context(patch.object(completion.pwd, "getpwnam", return_value=self.account))

    def queue(self):
        with patch("sys.stdout", new_callable=io.StringIO) as stdout:
            self.completion.queue_completion(self.config)
        self.queue_output = stdout.getvalue()
        return json.loads(self.request.read_text())["id"]

    def receipt(self, request):
        path = Path(self.completion._receipt_path(request))
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        return json.loads(path.read_text())

    def select_standalone_t3(self, version):
        self.account.pw_dir = str(self.root)
        binary = self.root / ".t3" / "runtime" / "versions" / version / "t3"
        binary.parent.mkdir(parents=True)
        self.account.pw_uid = (self.root / ".t3").stat().st_uid
        self.active_binary.return_value = str(binary)
        return str(binary)

    def test_queue_is_independent_and_latest_completed_setup_wins(self):
        old = self.queue()
        current = self.queue()
        self.assertEqual(self.receipt(current)["status"], "queued")
        self.assertEqual(stat.S_IMODE(self.request.stat().st_mode), 0o600)
        command = self.run.call_args.args[0]
        self.assertIn("--property=StandardInput=null", command)
        self.assertIn("--property=StandardOutput=null", command)
        self.assertIn("--property=Type=exec", command)
        self.assertEqual(command[-7:-3], [self.completion.sys.executable, "-I", "-B", self.completion.WORKER])
        self.assertFalse(any(arg.startswith(("--on-active=", "--timer-property=")) for arg in command))
        self.assertEqual(command[-3:-1], [current, str(os.getpid())])
        self.assertNotIn("--property=RemainAfterExit=yes", command)
        self.assertIn(f"journalctl -u basaltwater-t3-finish-{current}.service", self.queue_output)
        self.assertIn(self.completion._receipt_path(current), self.queue_output)
        self.assertEqual(self.completion.complete(old, 123, "456"), "superseded")
        self.service.assert_not_called()
        self.assertEqual(self.run.call_count, 2)  # dispatch only
        self.assertEqual(self.receipt(old)["status"], "superseded")
        self.assertEqual(self.completion.complete(current, 123, "456"), "ready")
        self.service.assert_called_once_with("human", 1000, "restart", "t3code")
        self.ready.assert_called_once_with("human", 1000, "127.0.0.1", 3773, "/home/human")
        receipt = self.receipt(current)
        self.assertEqual(receipt["status"], "ready")
        self.assertFalse(receipt["provider_turn_verified"])
        self.assertIsNone(receipt["issue"])
        self.assertEqual(receipt["restart"]["method"], "systemctl")
        self.assertEqual(receipt["agent_readiness"], "healthy")

    def test_final_record_checks_every_selected_tool_as_the_service_user(self):
        self.config = replace(self.config, system_type="agent_code_vm", agent_tools=list(AGENT_TOOLS))
        request = self.queue()
        self.run.reset_mock()
        events = []
        self.ready.side_effect = lambda *args: events.append("ready")

        def record(command, **kwargs):
            events.append("record")
            self.assertEqual(command[:6], ["/usr/sbin/runuser", "-u", "human", "--", "/usr/bin/env", "-i"])
            self.assertIn("HOME=/home/human", command)
            self.assertIn("XDG_RUNTIME_DIR=/run/user/1000", command)
            self.assertEqual(command[command.index(self.completion.WORKER):],
                             [self.completion.WORKER, "--record-readiness", *AGENT_TOOLS])
            self.assertEqual(kwargs["stdout"], subprocess.DEVNULL)
            self.assertEqual(kwargs["stderr"], subprocess.DEVNULL)
            return SimpleNamespace(returncode=3)

        self.run.side_effect = record
        self.assertEqual(self.completion.complete(request, 123, "456"), "ready")
        self.assertEqual(events, ["ready", "record"])
        self.assertEqual(self.receipt(request)["agent_readiness"], "unhealthy")
        self.assertFalse(self.receipt(request)["provider_turn_verified"])

    def test_record_timeout_or_legacy_request_cannot_turn_a_successful_restart_into_failure(self):
        for legacy in (False, True):
            request = self.queue()
            if legacy:
                data = json.loads(self.request.read_text())
                del data["agent_tools"]
                self.request.write_text(json.dumps(data))
            with patch.object(self.completion, "run", side_effect=TimeoutError("fixture-secret")) as record:
                self.assertEqual(self.completion.complete(request, 123, "456"), "ready")
                self.assertEqual(record.call_count, int(not legacy))
            receipt = self.receipt(request)
            self.assertEqual(receipt["agent_readiness"], "unavailable")
            self.assertNotIn("fixture-secret", json.dumps(receipt))

    def test_user_record_uses_redacted_doctor_results_and_rejects_root_or_unknown_tools(self):
        from common.service_tools.t3code_finish import record_readiness

        with (patch("os.geteuid", return_value=1000) as uid,
              patch("lib.agent.cli.inspect_agent_tools", return_value=[
                  {"tool": "claude", "installed": True, "healthy": True, "path": "/private/fixture-secret"},
              ]) as tools,
              patch("lib.agent.cli.inspect_host_readiness", return_value={"capability": "host", "healthy": True}),
              patch("lib.t3code_readiness.inspect_t3code", return_value={"capability": "t3code", "healthy": True}) as t3,
              patch("lib.agent.readiness.write_agent_readiness_record") as save):
            self.assertEqual(record_readiness(["claude"]), 0)
            tools.assert_called_once_with(["claude"])
            record = save.call_args.args[0]
            self.assertEqual(record["trigger"], "t3_setup")
            self.assertEqual([item["capability"] for item in record["capabilities"]], ["host", "t3code"])
            self.assertNotIn("fixture-secret", json.dumps(record))
            t3.return_value["healthy"] = False
            self.assertEqual(record_readiness(["claude"]), 3)
            with self.assertRaises(ValueError):
                record_readiness(["unrecognized"])
            uid.return_value = 0
            with self.assertRaises(ValueError):
                record_readiness(["claude"])
            self.assertEqual(save.call_count, 2)

    def test_newer_setup_without_t3_supersedes_queued_restart(self):
        request = self.queue()
        self.setup_revision.return_value = "b" * 64
        self.config.web_interfaces = []
        self.completion.queue_completion(self.config)

        self.assertEqual(self.completion.complete(request, 123, "456"), "superseded")
        self.assertEqual(self.receipt(request)["status"], "superseded")
        self.service.assert_not_called()
        self.restart.assert_not_called()

    def test_completion_rechecks_bind_overrides_before_restart(self):
        self.select_standalone_t3("0.1.13")
        path = self.root / ".t3" / "service.env"
        request = self.queue()
        path.write_text("T3CODE_PORT=3999\nTOKEN=fixture-secret\n")

        with patch("common.t3code_steps._run_as_login_user", return_value=SimpleNamespace(
            returncode=0, stdout='{"conflicts":["T3CODE_PORT"]}', stderr="fixture-secret",
        )), self.assertRaisesRegex(self.completion.CompletionError, "blocked by the service.env listener check"):
            self.completion.complete(request, 123, "456")

        receipt = self.receipt(request)
        self.assertEqual(receipt["issue"], "service_environment_unready")
        self.assertIsNone(receipt["restart"])
        self.assertNotIn("fixture-secret", json.dumps(receipt))
        self.service.assert_not_called()
        self.restart.assert_not_called()
        self.assertEqual(path.read_text(), "T3CODE_PORT=3999\nTOKEN=fixture-secret\n")

    def test_completion_refuses_legacy_state_created_after_queueing(self):
        self.select_standalone_t3("0.1.13")
        request = self.queue()
        legacy = self.root / ".t3" / "userdata" / "state.sqlite"
        legacy.parent.mkdir()
        legacy.write_bytes(b"retained V1 fixture")

        with self.assertRaisesRegex(self.completion.CompletionError, "managed database layout check"):
            self.completion.complete(request, 123, "456")

        receipt = self.receipt(request)
        self.assertEqual(receipt["issue"], "service_state_unready")
        self.assertIsNone(receipt["restart"])
        self.assertEqual(legacy.read_bytes(), b"retained V1 fixture")
        self.service.assert_not_called()
        self.restart.assert_not_called()
        self.ready.assert_not_called()

    def test_native_restart_uses_the_managed_runtime_and_checks_the_new_invocation(self):
        binary = self.select_standalone_t3("0.1.12")
        uid = self.account.pw_uid
        self.invocation.side_effect = ["a" * 32, "b" * 32]
        request = self.queue()

        with patch.object(self.completion.time, "monotonic", side_effect=[10.0, 12.125, 15.375]):
            self.assertEqual(self.completion.complete(request, 123, "456"), "ready")

        self.restart.assert_called_once_with([
            "/usr/sbin/runuser", "-u", "human", "--", "/usr/bin/env", "-i",
            f"HOME={self.root}", "USER=human", "LOGNAME=human",
            "PATH=/usr/sbin:/usr/bin:/sbin:/bin", f"XDG_RUNTIME_DIR=/run/user/{uid}",
            f"DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/{uid}/bus",
            binary, "service", "restart", "--base-dir", str(self.root / ".t3"),
        ], check=False, capture_output=True, timeout=180)
        self.service.assert_not_called()
        self.assertEqual(self.invocation.call_count, 2)
        self.ready.assert_called_once_with("human", uid, "127.0.0.1", 3773, str(self.root))
        self.assertEqual(self.receipt(request)["restart"], {
            "method": "t3_service", "elapsed_seconds": 2.125, "local_readiness_seconds": 3.25,
        })

    def test_older_t3_uses_systemctl(self):
        self.select_standalone_t3("0.1.11")
        request = self.queue()

        self.assertEqual(self.completion.complete(request, 123, "456"), "ready")

        self.restart.assert_not_called()
        self.invocation.assert_not_called()
        self.service.assert_called_once_with("human", self.account.pw_uid, "restart", "t3code")

    def test_native_restart_exit_zero_without_a_new_invocation_is_a_failure(self):
        self.select_standalone_t3("0.1.13")
        self.invocation.return_value = "a" * 32
        request = self.queue()

        with self.assertRaisesRegex(self.completion.CompletionError, "did not produce a new"):
            self.completion.complete(request, 123, "456")

        self.assertEqual(self.receipt(request)["issue"], "restart_not_observed")
        self.service.assert_not_called()
        self.ready.assert_not_called()

    def test_native_restart_timeout_does_not_attempt_a_second_restart(self):
        self.select_standalone_t3("0.1.13")
        request = self.queue()
        self.restart.side_effect = TimeoutError("fixture-secret from native restart")

        with self.assertRaisesRegex(self.completion.CompletionError, "start/reload failed"):
            self.completion.complete(request, 123, "456")

        receipt = self.receipt(request)
        self.assertEqual(receipt["issue"], "restart_failed")
        self.assertNotIn("fixture-secret", json.dumps(receipt))
        self.service.assert_not_called()
        self.ready.assert_not_called()

    def test_unfinished_setup_prevents_restart_and_service_failure_propagates(self):
        request = self.queue()
        store = OperationStateStore(str(self.root / "setup-operation.json"))
        record = store.begin("target_setup", "server_lite", "applying")
        store.close()
        with self.assertRaisesRegex(RuntimeError, "Unfinished setup"):
            self.completion.complete(request, 123, "456")
        self.service.assert_not_called()
        self.assertEqual(self.receipt(request)["issue"], "setup_unfinished")
        store.complete(record.operation_id)
        self.service.return_value.returncode = 1
        with self.assertRaisesRegex(RuntimeError, "start/reload failed"):
            self.completion.complete(request, 123, "456")
        self.ready.assert_not_called()
        self.assertEqual(self.receipt(request)["issue"], "restart_failed")

    def test_readiness_failure_retains_a_safe_code_without_application_output(self):
        request = self.queue()
        self.ready.side_effect = RuntimeError("fixture-secret from provider log")
        with self.assertRaisesRegex(self.completion.CompletionError, "readiness check failed"):
            self.completion.complete(request, 123, "456")
        receipt = self.receipt(request)
        self.assertEqual(receipt["status"], "failed")
        self.assertEqual(receipt["issue"], "readiness_failed")
        self.assertEqual(receipt["restart"]["method"], "systemctl")
        self.assertNotIn("local_readiness_seconds", receipt["restart"])
        self.assertNotIn("fixture-secret", json.dumps(receipt))

    def test_dispatch_failure_is_recorded_and_invalid_identity_cannot_write(self):
        self.run.return_value.returncode = 1
        with self.assertRaisesRegex(RuntimeError, "Could not queue"):
            self.queue()
        request = json.loads(self.request.read_text())["id"]
        self.assertEqual(self.receipt(request)["issue"], "dispatch_failed")
        before = set(self.root.iterdir())
        with self.assertRaises(ValueError):
            self.completion.complete("../invalid", 123, "456")
        self.assertEqual(set(self.root.iterdir()), before)

    def test_dispatch_timeout_does_not_claim_the_worker_failed_to_start(self):
        self.run.side_effect = subprocess.TimeoutExpired("systemd-run", 30)
        with patch("sys.stdout", new_callable=io.StringIO) as stdout, self.assertRaises(subprocess.TimeoutExpired):
            self.completion.queue_completion(self.config)
        request = json.loads(self.request.read_text())["id"]
        self.assertEqual(self.receipt(request)["status"], "dispatch_uncertain")
        self.assertIn(self.completion._receipt_path(request), stdout.getvalue())
        self.assertIn(f"journalctl -u basaltwater-t3-finish-{request}.service", stdout.getvalue())
        self.assertNotIn("will start/reload", stdout.getvalue())
        self.service.assert_not_called()

    def test_completion_accepts_configured_ipv4_and_ipv6_wildcard_listeners(self):
        for host in ("0.0.0.0", "::", "::1", "localhost"):
            with self.subTest(host=host):
                self.config.web_interface_host = host
                self.config.web_interface_sources = ["192.168.1.0/24"] if host in {"0.0.0.0", "::"} else []
                request = self.queue()
                self.completion.complete(request, 123, "456")
                self.ready.assert_called_with("human", 1000, host, 3773, "/home/human")

    def test_no_t3_or_dry_run_does_not_queue(self):
        with patch.object(self.completion, "is_dry_run", return_value=True):
            self.completion.queue_completion(self.config)
        self.config.web_interfaces = []
        self.completion.queue_completion(self.config)
        self.run.assert_not_called()
        self.assertFalse(self.request.exists())

    def test_pid_reuse_does_not_wait_on_an_unrelated_process(self):
        with patch.object(self.completion, "_process_start", return_value="other"), \
                patch.object(self.completion.os, "pidfd_open") as handle:
            self.wait_for_setup(123, "456")
            handle.assert_not_called()

    def test_worker_waits_for_setup_exit_and_refuses_to_interrupt_it_on_timeout(self):
        with patch.object(self.completion, "_process_start", return_value="456"), \
                patch.object(self.completion.os, "pidfd_open", return_value=99), \
                patch.object(self.completion.select, "select", return_value=([], [], [])) as wait, \
                patch.object(self.completion.os, "close") as close:
            with self.assertRaisesRegex(RuntimeError, "has not exited"):
                self.wait_for_setup(123, "456")
            wait.assert_called_once_with([99], [], [], 600)
            close.assert_called_once_with(99)

    def test_runner_saves_state_before_dispatch_and_reports_dispatch_failure(self):
        import remote_setup

        events = []
        self.config.notify_specs = [("discord", "https://example.invalid/webhook")]
        with ExitStack() as stack:
            stack.enter_context(patch.object(remote_setup, "SETUP_CONFIG_FILE", str(self.root / "setup.json")))
            stack.enter_context(patch("common.privilege_broker_steps.POLKIT_PATH", str(self.root / "rule")))
            stack.enter_context(patch("common.privilege_broker_steps.preflight_vm_operator"))
            stack.enter_context(patch.object(remote_setup, "enable_detected_build_runtimes"))
            stack.enter_context(patch.object(remote_setup, "print_setup_summary"))
            stack.enter_context(patch.object(remote_setup, "detect_os", return_value="Debian"))
            stack.enter_context(patch.object(remote_setup, "get_steps_for_system_type", side_effect=lambda _config: [
                ("Providers and skills", lambda config: events.append("steps")),
            ]))
            stack.enter_context(patch("plugins.post_setup.build_post_setup_steps", return_value=[]))
            stack.enter_context(patch.object(remote_setup, "_save_setup_state", side_effect=lambda config: events.append("state")))
            stack.enter_context(patch.object(remote_setup, "_begin_setup_operation"))
            stack.enter_context(patch.object(remote_setup, "_transition_setup_operation"))
            notify = stack.enter_context(patch.object(remote_setup, "_send_setup_notification", side_effect=lambda **kwargs: events.append("notify")))
            queue = stack.enter_context(patch.object(self.completion, "queue_completion", side_effect=lambda config: events.append("queue")))
            stdout = stack.enter_context(patch("sys.stdout", new_callable=io.StringIO))
            self.assertEqual(remote_setup._run_configured_setup(self.config, argparse.Namespace(dry_run=False)), 0)
            self.assertEqual(events, ["steps", "state", "queue", "notify"])
            self.assertTrue(notify.call_args.kwargs["success"])
            queue.reset_mock()
            self.assertEqual(remote_setup._run_configured_setup(self.config, argparse.Namespace(dry_run=True)), 0)
            queue.assert_not_called()
            stdout.truncate(0)
            stdout.seek(0)
            notify.reset_mock()
            queue.side_effect = RuntimeError("fixture dispatch failed")
            with self.assertRaisesRegex(RuntimeError, "fixture dispatch failed"):
                remote_setup._run_configured_setup(self.config, argparse.Namespace(dry_run=False))
            notify.assert_called_once()
            self.assertFalse(notify.call_args.kwargs["success"])
            self.assertNotIn("Remote setup complete!", stdout.getvalue())

            self.config.machine_type = "oci"
            events.clear()
            queue.reset_mock()
            self.assertEqual(remote_setup._run_configured_setup(self.config, argparse.Namespace(dry_run=False)), 0)
            queue.assert_not_called()
            self.assertEqual(events, ["steps", "state", "notify"])

    def test_successful_setup_retains_exclusion_through_final_report_and_cleanup(self):
        import remote_setup
        from lib.operation_state import OperationStateError

        marker = str(self.root / "setup-operation.json")
        competing = OperationStateStore(marker)
        self.addCleanup(competing.close)

        def assert_excluded():
            self.assertFalse(Path(marker).exists())
            with self.assertRaisesRegex(OperationStateError, "another process"):
                with competing.ownership():
                    pass

        def finish():
            remote_setup._begin_setup_operation(self.config)
            remote_setup._complete_setup_operation()
            assert_excluded()  # Notification and queueing boundary.
            return 0

        with patch.object(remote_setup, "SETUP_OPERATION_FILE", marker), \
                patch.object(remote_setup, "record_setup_activity"), \
                patch.object(remote_setup, "_run_main", side_effect=finish), \
                patch.object(remote_setup, "_remove_secret_payloads", side_effect=assert_excluded), \
                patch.object(remote_setup.SetupReport, "render", side_effect=assert_excluded):
            self.assertEqual(remote_setup.main(), 0)
        with competing.ownership():
            self.assertIsNone(competing.load())


if __name__ == "__main__":
    unittest.main()

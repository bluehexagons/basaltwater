"""Current runtime activation and retired-installation safeguards."""

from __future__ import annotations

import json
from contextlib import contextmanager
import fcntl
import io
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from lib import setup_common, setup_upgrade
from lib.operation_state import OperationStateStore


class SetupUpgradeTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.runtime = self.root / "opt/basaltwater"
        self.state = self.root / "var/lib/basaltwater"
        (self.root / "var").mkdir(mode=0o755)
        self.state.parent.mkdir(mode=0o755)
        self.source = self.root / "incoming"
        self.source.mkdir()
        entry = self.source / "basaltwater.py"
        entry.write_text("# new runtime\n")
        entry.chmod(0o644)
        self.enterContext(patch.object(setup_common, "REMOTE_INSTALL_DIR", str(self.runtime)))
        self.enterContext(patch.object(setup_common, "PERSISTENT_STATE_DIR", str(self.state)))
        self.enterContext(patch("web.webhook_build_steps.reject_legacy_build_services"))
        self.enterContext(patch("web.github_runner_steps.reject_active_legacy_runner"))

    def journal(self, value):
        directory = self.root / "var/lib/basaltwater-migration"
        directory.mkdir(parents=True, mode=0o700)
        journal = directory / "journal.json"
        journal.write_text(json.dumps(value))
        journal.chmod(0o600)
        return journal

    def test_fresh_setup_activates_current_runtime(self):
        previous_umask = os.umask(0o002)
        try:
            setup_upgrade.prepare_target_runtime(str(self.source), "agent")
        finally:
            os.umask(previous_umask)
        self.assertEqual((self.runtime / "basaltwater.py").read_text(), "# new runtime\n")
        self.assertEqual((self.runtime / "state").resolve(), self.state)
        self.assertEqual(stat.S_IMODE(self.state.stat().st_mode), 0o700)
        self.assertTrue((self.state / "setup-operation.json.lock").is_file())

    def test_adopt_source_moves_sibling_stage_without_copytree(self):
        opt = self.runtime.parent
        opt.mkdir(mode=0o755, exist_ok=True)
        sibling = opt / ".basaltwater-stage.abc123"
        sibling.mkdir(mode=0o700)
        entry = sibling / "basaltwater.py"
        entry.write_text("# adopted runtime\n")
        entry.chmod(0o644)
        with patch.object(setup_common.shutil, "copytree", side_effect=AssertionError("unexpected copytree")):
            setup_upgrade.prepare_target_runtime(str(sibling), "agent", adopt_source=True)
        self.assertFalse(sibling.exists())
        self.assertEqual((self.runtime / "basaltwater.py").read_text(), "# adopted runtime\n")
        self.assertEqual(stat.S_IMODE(self.runtime.stat().st_mode), 0o755)
        self.assertEqual((self.runtime / "state").resolve(), self.state)

    def test_first_upgrade_refuses_active_legacy_worker_even_with_coordinator(self):
        unit = self.root / "etc/systemd/system/basaltwater-build-host.service"
        unit.parent.mkdir(parents=True)
        unit.write_text("[Service]\nExecStart=old-worker\n")
        for installed in (False, True):
            with self.subTest(coordinator=installed):
                if installed:
                    (self.root / "var/lib/basaltwater-build-coordinator").mkdir(parents=True)
                with patch("lib.builds.coordinator.run", return_value=subprocess.CompletedProcess(
                    [], 0, "LoadState=loaded\nActiveState=active\n", "",
                )), patch.object(setup_common, "_activate_local_runtime") as activate:
                    with self.assertRaisesRegex(RuntimeError, "legacy managed build-host"):
                        setup_upgrade.prepare_target_runtime(str(self.source), "agent")
                activate.assert_not_called()

    def test_runner_upgrade_quiesces_legacy_service_under_setup_ownership(self):
        marker = self.state / "setup-operation.json"
        events = []

        def observe(**kwargs):
            self.assertEqual(kwargs, {"stop_idle": True})
            with marker.with_suffix(".json.lock").open("rb") as descriptor:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            events.append("quiesced")

        with patch("web.github_runner_steps.reject_active_legacy_runner", side_effect=observe) as guard, \
             patch.object(setup_common, "_activate_local_runtime", side_effect=lambda _: events.append("activated")):
            setup_upgrade.prepare_target_runtime(str(self.source), "agent", upgrade_github_runner=True)
            self.assertEqual(events, ["quiesced", "activated"])
            guard.reset_mock()
            store = OperationStateStore(str(marker))
            store.begin("target_setup", "server_github_runner", "applying")
            store.close()
            with self.assertRaisesRegex(ValueError, "Unfinished target setup"):
                setup_upgrade.prepare_target_runtime(str(self.source), "agent", upgrade_github_runner=True)
            guard.assert_not_called()

    def test_build_host_upgrade_quiesces_legacy_worker_under_setup_ownership(self):
        marker = self.state / "setup-operation.json"
        events = []

        def observe(root, **kwargs):
            self.assertEqual(root, self.root)
            self.assertEqual(kwargs, {"stop_idle": True})
            with marker.with_suffix(".json.lock").open("rb") as descriptor:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            events.append("quiesced")

        with patch("lib.builds.coordinator.reject_active_legacy_worker", side_effect=observe) as guard, \
             patch.object(setup_common, "_activate_local_runtime", side_effect=lambda _: events.append("activated")):
            setup_upgrade.prepare_target_runtime(str(self.source), "agent", upgrade_build_host=True)
            self.assertEqual(events, ["quiesced", "activated"])
            guard.reset_mock()
            store = OperationStateStore(str(marker))
            store.begin("target_setup", "server_lite", "applying")
            store.close()
            with self.assertRaisesRegex(ValueError, "Unfinished target setup"):
                setup_upgrade.prepare_target_runtime(str(self.source), "agent", upgrade_build_host=True)
            guard.assert_not_called()

    def test_relocated_worker_upgrade_runs_inside_maintenance_drain(self):
        (self.root / "var/lib/basaltwater-build-coordinator").mkdir(parents=True)
        events = []

        @contextmanager
        def maintenance(**kwargs):
            self.assertEqual(kwargs, {"release_drain": False})
            events.append("drain")
            yield
            events.append("retained")

        @contextmanager
        def relocated(root):
            self.assertEqual(root, self.root)
            events.append("stop-worker")
            yield
            events.append("start-worker")

        with patch("lib.builds.coordinator.maintenance", side_effect=maintenance), \
             patch("lib.builds.coordinator.relocated_worker_upgrade", side_effect=relocated), \
             patch.object(setup_common, "_activate_local_runtime", side_effect=lambda _: events.append("activate")), \
             patch.object(setup_upgrade, "repair_syncthing_state_access", side_effect=lambda _: events.append("repair")):
            setup_upgrade.prepare_target_runtime(str(self.source), "agent")
        self.assertEqual(events, ["drain", "stop-worker", "activate", "repair", "start-worker", "retained"])

    def test_module_move_restarts_only_a_managed_web_panel(self):
        old_module = self.runtime / "lib/agent_inbox.py"
        old_module.parent.mkdir(parents=True)
        unit = self.root / "etc/systemd/system/basaltwater-web-panel.service"
        unit.parent.mkdir(parents=True)

        def activate(_source):
            old_module.unlink(missing_ok=True)

        restart = ["systemctl", "try-restart", unit.name]
        cases = (
            ("no panel", True, False, activate, None, []),
            ("current layout", False, True, activate, None, []),
            ("source kept", True, True, lambda _: None, None, []),
            ("moved", True, True, activate, None, [restart]),
            ("restart failed", True, True, activate, RuntimeError("failed"), [restart]),
        )
        for name, old_layout, panel, activation, error, expected in cases:
            with self.subTest(name), \
                 patch.object(setup_common, "_activate_local_runtime", side_effect=activation), \
                 patch("lib.remote_utils.run", side_effect=error) as run, \
                 patch("sys.stdout", new_callable=io.StringIO) as output:
                old_module.unlink(missing_ok=True)
                unit.unlink(missing_ok=True)
                if old_layout:
                    old_module.touch()
                if panel:
                    unit.touch()
                setup_upgrade.prepare_target_runtime(str(self.source), "agent")
                self.assertEqual([call.args[0] for call in run.call_args_list], expected)
                self.assertEqual("could not restart" in output.getvalue(), error is not None)

    def test_retired_runtime_or_state_is_untouched(self):
        for relative in ("opt/infra_tools", "opt/infra-tools", "var/lib/infra_tools", "var/lib/infra-tools"):
            with self.subTest(relative=relative):
                legacy = self.root / relative
                legacy.mkdir(parents=True)
                secret = legacy / "credentials.json"
                secret.write_text("private")
                before = secret.read_bytes(), secret.stat().st_ino
                with patch.object(setup_common, "_activate_local_runtime") as activate:
                    with self.assertRaisesRegex(ValueError, "Retired.*intermediate"):
                        setup_upgrade.prepare_target_runtime(str(self.source), "agent")
                activate.assert_not_called()
                self.assertEqual((secret.read_bytes(), secret.stat().st_ino), before)
                secret.unlink()
                legacy.rmdir()

    def test_builder_runtime_activation_drains_before_replacing_modules(self):
        (self.root / "var/lib/basaltwater-build-coordinator").mkdir(parents=True)
        events = []

        @contextmanager
        def maintenance(**kwargs):
            self.assertEqual(kwargs, {"release_drain": False})
            events.append("drain")
            yield
            events.append("retained")

        with patch("lib.builds.coordinator.maintenance", side_effect=maintenance), \
             patch.object(setup_common, "_activate_local_runtime", side_effect=lambda _: events.append("activate")), \
             patch.object(setup_upgrade, "repair_syncthing_state_access", side_effect=lambda _: events.append("repair")):
            setup_upgrade.prepare_target_runtime(str(self.source), "agent")
        self.assertEqual(events, ["drain", "activate", "repair", "retained"])
        with patch("lib.builds.coordinator.maintenance", side_effect=RuntimeError("active build")), \
             patch.object(setup_common, "_activate_local_runtime") as activate:
            with self.assertRaisesRegex(RuntimeError, "active build"):
                setup_upgrade.prepare_target_runtime(str(self.source), "agent")
        activate.assert_not_called()

    def test_completed_journal_remains_opaque_and_setup_proceeds(self):
        journal = self.journal({"status": "complete", "actions": ["historical data"]})
        before = journal.read_bytes(), journal.stat().st_ino
        setup_upgrade.prepare_target_runtime(str(self.source), "agent")
        self.assertEqual((journal.read_bytes(), journal.stat().st_ino), before)

    def test_incomplete_or_malformed_journal_blocks_activation(self):
        journal = self.journal({"status": "planned"})
        with patch.object(setup_common, "_activate_local_runtime") as activate:
            for content in ('{"status":"planned"}', '[]', '{"status":"recovered"}', "invalid"):
                with self.subTest(content=content):
                    journal.write_text(content)
                    with self.assertRaises(ValueError):
                        setup_upgrade.prepare_target_runtime(str(self.source), "agent")
                    self.assertEqual(journal.read_text(), content)
        activate.assert_not_called()

    def test_unfinished_unit_recovery_blocks_replacement(self):
        directory = self.root / "etc/systemd/system"
        directory.mkdir(parents=True)
        for brand in ("infra-tools", "basaltwater"):
            marker = directory / f".{brand}-unit-operation.json"
            marker.write_text("{}")
            with patch.object(setup_common, "_activate_local_runtime") as activate:
                with self.assertRaisesRegex(ValueError, "Unfinished systemd unit replacement"):
                    setup_upgrade.prepare_target_runtime(str(self.source), "agent")
            activate.assert_not_called()
            self.assertEqual(marker.read_text(), "{}")
            marker.unlink()

    def test_runtime_replacement_preserves_syncthing_traversal(self):
        self.state.mkdir(mode=0o710)
        home = self.state / "syncthing"
        home.mkdir()
        original_stat = Path.stat

        def owned_stat(path, *args, **kwargs):
            result = original_stat(path, *args, **kwargs)
            if path == home:
                fields = list(result)
                fields[4] = os.geteuid() + 1
                return os.stat_result(fields)
            return result

        with patch.object(Path, "stat", owned_stat), \
             patch.object(setup_upgrade.shutil, "which", return_value="/usr/bin/tool"), \
             patch.object(setup_upgrade.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "user::rwx\ngroup::---\nother::---\n", "")) as run:
            setup_upgrade.prepare_target_runtime(str(self.source), "agent")
        self.assertEqual(run.call_args.args[0], ["setfacl", "--set-file=-", "--", str(home.parent)])
        self.assertIn(f"user:{os.geteuid() + 1}:--x", run.call_args.kwargs["input"])

    def test_failed_runtime_staging_preserves_existing_traversal_mask(self):
        self.state.mkdir(mode=0o700)
        self.state.chmod(0o710)
        with patch.object(setup_common.shutil, "copytree", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(OSError, "disk full"):
                setup_upgrade.prepare_target_runtime(str(self.source), "agent")
        self.assertEqual(stat.S_IMODE(self.state.stat().st_mode), 0o710)

    def test_traversal_does_not_unmask_existing_acl_rights(self):
        before = "user::rwx\nuser:1001:rwx\ngroup::rwx\nmask::r--\nother::---\n"
        after = setup_upgrade._traversal_acl(before, 1001)
        self.assertIn("user:1001:r-x\n", after)
        self.assertIn("group::r--\n", after)

    def test_runtime_activation_checks_setup_guard_before_displacing_source(self):
        self.state.mkdir(mode=0o700)
        marker = self.state / "setup-operation.json"
        store = OperationStateStore(str(marker))
        record = store.begin("target_setup", "server_web", "applying")
        store.close()
        with patch.object(setup_common, "_activate_local_runtime") as activate:
            with self.assertRaisesRegex(ValueError, "Unfinished target setup"):
                setup_upgrade.prepare_target_runtime(str(self.source), "agent")
            store.transition(record.operation_id, "recovery", status="recovery_required")
            store.close()
            with self.assertRaisesRegex(ValueError, "Unfinished target setup"):
                setup_upgrade.prepare_target_runtime(
                    str(self.source), "agent", bootstrap_build_target=True,
                )
        activate.assert_not_called()
        # Ordinary setup retains the runner's existing explicit recovery path.
        setup_upgrade.prepare_target_runtime(str(self.source), "agent")

    def test_runtime_replacement_excludes_typed_requests_through_acl_repair(self):
        from contextlib import contextmanager

        (self.root / "etc/basaltwater/build-target").mkdir(parents=True)
        held = False

        @contextmanager
        def lease(**kwargs):
            nonlocal held
            self.assertEqual(kwargs, {"installer": True})
            held = True
            try:
                yield
            finally:
                held = False

        def protected(*_args):
            self.assertTrue(held)

        with patch.object(setup_upgrade, "target_lease", side_effect=lease), \
             patch.object(setup_common, "_activate_local_runtime", side_effect=protected), \
             patch.object(setup_upgrade, "repair_syncthing_state_access", side_effect=protected):
            setup_upgrade.prepare_target_runtime(str(self.source), "agent")
        self.assertFalse(held)
        with patch.object(setup_upgrade, "target_lease", side_effect=RuntimeError("active request")), \
             patch.object(setup_common, "_activate_local_runtime") as activate:
            with self.assertRaisesRegex(RuntimeError, "active request"):
                setup_upgrade.prepare_target_runtime(str(self.source), "agent")
        activate.assert_not_called()


if __name__ == "__main__":
    unittest.main()

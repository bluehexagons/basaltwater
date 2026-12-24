"""Fault injection at systemd transaction boundaries, without system mutation."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from lib import unit_transaction as units


class TestUnitTransaction(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.path = self.root / "demo.timer"
        self.path.write_text("old unit")
        self.path.chmod(0o640)
        self.active = "active"
        self.substate = "running"
        self.enabled = "enabled"
        self.failure = None
        self.commands = []
        self.runner = patch.object(units, "run", side_effect=self.run_command)
        self.runner.start()
        self.addCleanup(self.runner.stop)
        self.dry = patch.object(units, "is_dry_run", return_value=False)
        self.dry.start()
        self.addCleanup(self.dry.stop)

    def run_command(self, command, **kwargs):
        self.commands.append(command)
        if command[0] == "systemd-analyze":
            self.assertEqual(self.path.read_text(), "old unit")
        if command[:2] == self.failure:
            self.failure = None
            raise subprocess.CalledProcessError(1, command)
        output = ""
        if command[:2] == ["systemctl", "show"]:
            output = f"LoadState=loaded\nActiveState={self.active}\nSubState={self.substate}\nUnitFileState={self.enabled}\n"
            output += f"FragmentPath={self.root / command[2]}\nNeedDaemonReload=no\n"
        elif command[:2] == ["systemctl", "enable"]:
            self.enabled = "enabled-runtime" if "--runtime" in command else "enabled"
        elif command[:2] == ["systemctl", "disable"]:
            self.enabled = "disabled"
        elif command[:2] == ["systemctl", "restart"]:
            self.active = "active"
        elif command[:2] == ["systemctl", "stop"]:
            self.active = "inactive"
        return subprocess.CompletedProcess(command, 0, output, "")

    def replace(self):
        units.replace_units({"demo.timer": "new unit"}, activate=("demo.timer",), unit_dir=str(self.root))

    def test_success_replaces_without_deleting_or_stopping_old_unit(self):
        self.replace()
        self.assertEqual(self.path.read_text(), "new unit")
        self.assertNotIn(["systemctl", "stop", "demo.timer"], self.commands)
        self.assertFalse((self.root / ".basaltwater-unit-operation.json").exists())

    def test_unchanged_timer_preserves_files_schedule_and_last_recovery_result(self):
        self.path.chmod(0o644)
        previous = self.path.stat()
        last = self.root / ".basaltwater-unit-operation.json.last.json"
        last.write_text("retained result")
        with patch.object(units, "write_text_atomic", wraps=units.write_text_atomic) as write, patch.object(
            units.OperationStateStore, "begin", side_effect=AssertionError("unnecessary transaction"),
        ):
            units.replace_units({"demo.timer": "old unit"}, activate=("demo.timer",),
                                unit_dir=str(self.root), preserve_unchanged=True)
        write.assert_not_called()
        self.assertEqual((self.path.stat().st_ino, self.path.stat().st_mtime_ns),
                         (previous.st_ino, previous.st_mtime_ns))
        self.assertEqual(last.read_text(), "retained result")
        self.assertTrue(self.commands)
        self.assertTrue(all(command[:2] == ["systemctl", "show"] for command in self.commands))

    def test_current_companion_service_can_execute_without_interrupting_it(self):
        self.path.chmod(0o644)
        service = self.root / "demo.service"
        service.write_text("oneshot")
        service.chmod(0o644)
        command = self.run_command

        def running(args, **kwargs):
            result = command(args, **kwargs)
            if args[:3] == ["systemctl", "show", "demo.service"]:
                result.stdout = result.stdout.replace("ActiveState=active", "ActiveState=activating")
            return result

        with patch.object(units, "run", side_effect=running):
            units.replace_units({"demo.service": "oneshot", "demo.timer": "old unit"},
                                activate=("demo.timer",), unit_dir=str(self.root), preserve_unchanged=True)
        self.assertTrue(all(command[:2] == ["systemctl", "show"] for command in self.commands))
        self.assertEqual({command[2] for command in self.commands}, {"demo.timer", "demo.service"})

    def test_template_companion_falls_back_without_querying_abstract_service(self):
        self.path.chmod(0o644)
        template = self.root / "demo@.service"
        template.write_text("template")
        template.chmod(0o644)
        units.replace_units({"demo@.service": "template", "demo.timer": "old unit"},
                            activate=("demo.timer",), unit_dir=str(self.root), preserve_unchanged=True)
        self.assertIn(["systemctl", "restart", "demo.timer"], self.commands)
        self.assertFalse(any(command[0] == "systemctl" and "demo@.service" in command for command in self.commands))

    def test_changed_files_or_unconfirmed_loaded_definition_use_recoverable_replacement(self):
        command = self.run_command
        cases = (
            ("content", None), ("mode", None), ("owner", None), ("inactive", None),
            ("disabled", None), ("runtime-enabled", None),
            ("NeedDaemonReload=no", "NeedDaemonReload=yes"),
            ("NeedDaemonReload=no\n", ""),
            (f"FragmentPath={self.path}", "FragmentPath=/vendor/demo.timer"),
            ("LoadState=loaded", "LoadState=not-found"),
        )
        for before, after in cases:
            with self.subTest(drift=before):
                self.commands.clear()
                self.path.write_text("old unit")
                self.path.chmod(0o640 if before == "mode" else 0o644)
                self.active = "inactive" if before == "inactive" else "active"
                self.enabled = {"disabled": "disabled", "runtime-enabled": "enabled-runtime"}.get(before, "enabled")

                def run(args, **kwargs):
                    result = command(args, **kwargs)
                    if after is not None and "FragmentPath" in args[-2]:
                        result.stdout = result.stdout.replace(before, after)
                    return result

                snapshot = units.snapshot_unit_file

                def inspect(path):
                    result = snapshot(path)
                    if before == "owner" and result is not None:
                        result["uid"] += 1
                    return result

                with patch.object(units, "run", side_effect=run), patch.object(
                    units, "snapshot_unit_file", side_effect=inspect,
                ):
                    units.replace_units({"demo.timer": "new unit" if before == "content" else "old unit"},
                                        activate=("demo.timer",), unit_dir=str(self.root), preserve_unchanged=True)
                if before in {"inactive", "disabled", "runtime-enabled"}:
                    self.assertNotIn(["systemctl", "daemon-reload"], self.commands)
                    if before != "inactive":
                        self.assertIn(["systemctl", "enable", "demo.timer"], self.commands)
                else:
                    self.assertIn(["systemctl", "daemon-reload"], self.commands)
                self.assertIn(["systemctl", "restart", "demo.timer"], self.commands)
                result = json.loads((self.root / ".basaltwater-unit-operation.json.last.json").read_text())
                self.assertEqual(result["outcome"], "succeeded")

    def test_stale_companion_definition_requires_reload_even_when_timer_is_current(self):
        self.path.chmod(0o644)
        service = self.root / "demo.service"
        service.write_text("oneshot")
        service.chmod(0o644)
        command = self.run_command

        def stale(args, **kwargs):
            result = command(args, **kwargs)
            if args[:3] == ["systemctl", "show", "demo.service"]:
                result.stdout = result.stdout.replace("NeedDaemonReload=no", "NeedDaemonReload=yes")
            return result

        with patch.object(units, "run", side_effect=stale):
            units.replace_units({"demo.timer": "old unit", "demo.service": "oneshot"},
                                activate=("demo.timer",), unit_dir=str(self.root), preserve_unchanged=True)
        self.assertIn(["systemctl", "daemon-reload"], self.commands)
        self.assertNotIn(["systemctl", "restart", "demo.service"], self.commands)

    def test_unchanged_units_cannot_bypass_operation_ownership_or_recovery(self):
        self.path.chmod(0o644)
        store = units.OperationStateStore(str(self.root / ".basaltwater-unit-operation.json"))
        with store.ownership():
            with self.assertRaisesRegex(ValueError, "another process"):
                units.replace_units({"demo.timer": "old unit"}, activate=("demo.timer",),
                                    unit_dir=str(self.root), preserve_unchanged=True)
        record = store.begin("unit-replacement", str(self.root), "staging")
        store.close()
        with self.assertRaisesRegex(ValueError, "Unfinished"):
            units.replace_units({"demo.timer": "old unit"}, activate=("demo.timer",),
                                unit_dir=str(self.root), preserve_unchanged=True)
        self.assertEqual(store.load(), record)
        self.assertEqual(self.commands, [])

    def test_unchanged_loaded_service_restarts_without_verify_reload_or_enable(self):
        service = self.root / "demo.service"
        service.write_text("current service")
        service.chmod(0o644)
        verify = Mock()
        units.replace_units({"demo.service": "current service"}, activate=("demo.service",),
                            unit_dir=str(self.root), verify=verify)
        verify.assert_called_once_with()
        self.assertIn(["systemctl", "restart", "demo.service"], self.commands)
        self.assertFalse(any(command[0] == "systemd-analyze" for command in self.commands))
        self.assertNotIn(["systemctl", "daemon-reload"], self.commands)
        self.assertNotIn(["systemctl", "enable", "demo.service"], self.commands)

    def test_unchanged_loaded_quiesced_timer_skips_disable_reload_and_enable(self):
        service = self.root / "demo.service"
        service.write_text("[Service]\nType=oneshot\n")
        service.chmod(0o644)
        self.path.chmod(0o644)
        original = self.run_command

        def command(args, **kwargs):
            result = original(args, **kwargs)
            if args[:3] == ["systemctl", "show", "demo.service"]:
                result.stdout = (
                    f"LoadState=loaded\nActiveState=inactive\nSubState=dead\nUnitFileState=static\n"
                    f"FragmentPath={service}\nNeedDaemonReload=no\nType=oneshot\n"
                )
            return result

        with patch.object(units, "run", side_effect=command):
            units.replace_units(
                {"demo.service": "[Service]\nType=oneshot\n", "demo.timer": "old unit"},
                activate=("demo.timer",),
                deactivate=("demo.timer",),
                start_once=("demo.service",),
                unit_dir=str(self.root),
            )
        self.assertIn(["systemctl", "stop", "demo.timer"], self.commands)
        self.assertIn(["systemctl", "start", "demo.service"], self.commands)
        self.assertIn(["systemctl", "restart", "demo.timer"], self.commands)
        self.assertFalse(any(command[0] == "systemd-analyze" for command in self.commands))
        self.assertNotIn(["systemctl", "disable", "demo.timer"], self.commands)
        self.assertNotIn(["systemctl", "daemon-reload"], self.commands)
        self.assertNotIn(["systemctl", "enable", "demo.timer"], self.commands)

    def test_preservation_rejects_service_activation_and_callback_shortcuts(self):
        for settings in ({"activate": ("demo.service",)}, {"deactivate": ("demo.timer",)},
                         {"prepare": Mock()}, {"preserve_unchanged": "yes"}):
            with self.subTest(settings=settings), self.assertRaises(ValueError):
                units.replace_units({"demo.timer": "old unit", "demo.service": "service"},
                                    unit_dir=str(self.root), **{
                                        "activate": ("demo.timer",), "preserve_unchanged": True, **settings,
                                    })
        self.assertEqual(self.commands, [])

    def test_failed_service_waiting_to_restart_can_be_repaired(self):
        self.active, self.substate = "activating", "auto-restart"
        units.replace_units({"demo.service": "repaired service"},
                            activate=("demo.service",), unit_dir=str(self.root))
        self.assertEqual(self.active, "active")
        self.assertEqual((self.root / "demo.service").read_text(), "repaired service")
        self.assertFalse((self.root / ".basaltwater-unit-operation.json").exists())

    def test_failed_repair_restores_definition_without_restarting_broken_service(self):
        service = self.root / "demo.service"
        service.write_text("broken service")
        self.active, self.substate = "activating", "auto-restart"
        self.failure = ["systemctl", "restart"]
        with self.assertRaises(subprocess.CalledProcessError):
            units.replace_units({"demo.service": "repaired service"},
                                activate=("demo.service",), unit_dir=str(self.root))
        self.assertEqual(service.read_text(), "broken service")
        self.assertEqual(self.active, "inactive")
        self.assertEqual(self.commands.count(["systemctl", "restart", "demo.service"]), 1)
        self.assertFalse((self.root / ".basaltwater-unit-operation.json").exists())

    def test_start_stop_reload_and_incomplete_states_still_block_replacement(self):
        for active, substate in (("activating", "start"), ("activating", "start-pre"),
                                 ("activating", ""), ("deactivating", "stop"),
                                 ("reloading", "reload"), ("unknown", "unknown"),
                                 ("activating", "auto-restart")):
            with self.subTest(active=active, substate=substate):
                self.active, self.substate = active, substate
                # Services still reject actual transitions. The auto-restart
                # exception never applies to timers or other activators.
                name = "demo.timer" if substate == "auto-restart" else "demo.service"
                with self.assertRaisesRegex(RuntimeError, f"active={active}, sub={substate}"):
                    units.replace_units({name: "new unit"}, activate=(name,), unit_dir=str(self.root))
                self.assertEqual(self.path.read_text(), "old unit")
                self.assertFalse(any(command[1] in {"enable", "restart", "daemon-reload"} for command in self.commands))

    def test_removal_must_stop_automatic_restarts_before_deleting_service(self):
        service = self.root / "demo.service"
        service.write_text("broken service")
        self.active, self.substate = "activating", "auto-restart"
        original = self.run_command
        def command(args, **kwargs):
            if args == ["systemctl", "stop", "demo.service"]:
                return subprocess.CompletedProcess(args, 0, "", "")
            return original(args, **kwargs)
        with patch.object(units, "run", side_effect=command), self.assertRaises(units.UnitRecoveryError) as error:
            units.remove_units(("demo.service",), unit_dir=str(self.root))
        self.assertIn("verification", str(error.exception.__cause__))
        self.assertTrue(Path(error.exception.marker_path).is_file())
        self.assertEqual(service.read_text(), "broken service")

    def test_socket_activation_stages_template_without_enabling_it(self):
        units.replace_units({"shell.socket": "socket", "shell@.service": "login"},
                            activate=("shell.socket",), unit_dir=str(self.root))
        self.assertEqual((self.root / "shell@.service").read_text(), "login")
        self.assertIn(["systemctl", "restart", "shell.socket"], self.commands)
        self.assertFalse(any("shell@.service" in command for command in self.commands if command[0] == "systemctl"))
        for invalid in ("shell@@.service", "shell@root.service", "shell@.socket"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                units.replace_units({invalid: "bad"}, activate=(), unit_dir=str(self.root))
        with self.assertRaisesRegex(ValueError, "template"):
            units.replace_units({"shell@.service": "bad"}, activate=("shell@.service",), unit_dir=str(self.root))

    def test_mount_names_accept_systemd_path_escapes_but_reject_unsafe_names(self):
        for base in ("mnt-assets", "123-data", r"mnt-projects\x2dold", r"mnt-share\x25h", "-"):
            with self.subTest(base=base):
                pair = {base + ".mount": "mount", base + ".automount": "automount"}
                units.replace_units(pair, activate=(), unit_dir=str(self.root))
                for name in pair:
                    self.assertEqual((self.root / name).read_text(), pair[name])
        for name in ("../bad.mount", "a/b.automount", "..mount", "...automount",
                     "mnt-evil\n.mount", r"mnt-\q.mount", "a" * 250 + ".automount"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                units.replace_units({name: "bad"}, activate=(), unit_dir=str(self.root))

    def test_deactivation_requires_unique_staged_unit_names(self):
        for deactivate in (("missing.mount",), ("demo.timer", "demo.timer")):
            with self.subTest(deactivate=deactivate), self.assertRaises(ValueError):
                units.replace_units({"demo.timer": "new"}, activate=(), deactivate=deactivate, unit_dir=str(self.root))
        self.assertEqual(self.path.read_text(), "old unit")
        self.assertEqual(self.commands, [])

    def test_prepare_runs_after_deactivation_before_publication_with_original_snapshot(self):
        def prepare():
            self.assertEqual((self.active, self.enabled), ("inactive", "disabled"))
            self.assertEqual(self.path.read_text(), "old unit")
            marker = json.loads((self.root / ".basaltwater-unit-operation.json").read_text())
            backup = Path(marker["context"]["backup_dir"]) / "previous.json"
            self.assertEqual(json.loads(backup.read_text())["states"]["demo.timer"]["ActiveState"], "active")
            self.commands.append(["prepare"])

        callback = Mock(side_effect=prepare)
        units.replace_units({"demo.timer": "new unit"}, activate=("demo.timer",),
                            deactivate=("demo.timer",), prepare=callback, unit_dir=str(self.root))
        callback.assert_called_once_with()
        self.assertLess(self.commands.index(["systemctl", "disable", "demo.timer"]),
                        self.commands.index(["prepare"]))
        self.assertLess(self.commands.index(["prepare"]), self.commands.index(["systemctl", "daemon-reload"]))
        self.assertEqual(self.path.read_text(), "new unit")
        self.assertEqual((self.active, self.enabled), ("active", "enabled"))

    def test_prepare_failure_or_interruption_restores_units_but_not_callback_side_effects(self):
        effect = self.root / "callback-effect"
        for failure in (OSError("preparation failed"), KeyboardInterrupt()):
            with self.subTest(failure=type(failure).__name__):
                self.commands.clear()

                def prepare():
                    effect.write_text("not rolled back")
                    raise failure

                callback = Mock(side_effect=prepare)
                with self.assertRaises(type(failure)):
                    units.replace_units({"demo.timer": "new unit"}, activate=("demo.timer",),
                                        deactivate=("demo.timer",), prepare=callback, unit_dir=str(self.root))
                callback.assert_called_once_with()
                self.assertEqual(self.path.read_text(), "old unit")
                self.assertEqual(self.path.stat().st_mode & 0o777, 0o640)
                self.assertEqual((self.active, self.enabled), ("active", "enabled"))
                self.assertEqual(effect.read_text(), "not rolled back")
                self.assertFalse((self.root / ".basaltwater-unit-operation.json").exists())
                result = json.loads((self.root / ".basaltwater-unit-operation.json.last.json").read_text())
                self.assertEqual(result["outcome"], "rolled_back")

    def test_not_found_state_does_not_skip_active_or_enabled_deactivation(self):
        original = self.run_command

        def command(args, **kwargs):
            result = original(args, **kwargs)
            result.stdout = result.stdout.replace("LoadState=loaded", "LoadState=not-found")
            return result

        def prepare():
            self.assertEqual(self.active, "inactive")
            self.assertNotIn(self.enabled, {"enabled", "enabled-runtime"})
            self.assertEqual(self.path.read_text(), "old unit")

        for active, enabled in (("active", "enabled"), ("active", "static"),
                                 ("inactive", "enabled-runtime"), ("inactive", "disabled")):
            with self.subTest(active=active, enabled=enabled), patch.object(units, "run", side_effect=command):
                self.path.write_text("old unit")
                self.active, self.enabled = active, enabled
                self.commands.clear()
                units.replace_units({"demo.timer": "new unit"}, activate=(), deactivate=("demo.timer",),
                                    prepare=prepare, unit_dir=str(self.root))
                self.assertEqual(self.path.read_text(), "new unit")
                self.assertEqual(["systemctl", "stop", "demo.timer"] in self.commands, active == "active")

    def test_prepare_is_skipped_when_validation_or_deactivation_fails(self):
        for failure in (["systemd-analyze", "verify"], ["systemctl", "stop"], ["systemctl", "disable"]):
            with self.subTest(failure=failure):
                self.failure = failure
                callback = Mock()
                with self.assertRaises(subprocess.CalledProcessError):
                    units.replace_units({"demo.timer": "new unit"}, activate=("demo.timer",),
                                        deactivate=("demo.timer",), prepare=callback, unit_dir=str(self.root))
                callback.assert_not_called()
                self.assertEqual(self.path.read_text(), "old unit")
                self.assertEqual((self.active, self.enabled), ("active", "enabled"))

    def test_prepare_failure_retains_recovery_evidence_when_rollback_fails(self):
        self.failure = ["systemctl", "daemon-reload"]
        callback = Mock(side_effect=OSError("preparation failed"))
        with self.assertRaises(units.UnitRecoveryError) as error:
            units.replace_units({"demo.timer": "new unit"}, activate=("demo.timer",),
                                deactivate=("demo.timer",), prepare=callback, unit_dir=str(self.root))
        self.assertTrue(Path(error.exception.marker_path).is_file())
        self.assertTrue((Path(error.exception.backup_dir) / "previous.json").is_file())
        with self.assertRaisesRegex(ValueError, "Unfinished"):
            units.replace_units({"demo.timer": "new unit"}, activate=("demo.timer",),
                                deactivate=("demo.timer",), prepare=callback, unit_dir=str(self.root))
        callback.assert_called_once_with()

    def test_dry_run_skips_prepare_and_creates_no_transaction_files(self):
        callback = Mock()
        with patch.object(units, "is_dry_run", return_value=True):
            units.replace_units({"demo.timer": "new unit"}, activate=("demo.timer",),
                                deactivate=("demo.timer",), prepare=callback, unit_dir=str(self.root))
        callback.assert_not_called()
        self.assertEqual(self.commands, [])
        self.assertEqual(self.path.read_text(), "old unit")
        self.assertFalse(list(self.root.glob(".basaltwater-*")))

    def test_template_removal_does_not_query_or_stop_an_abstract_service(self):
        (self.root / "shell@.service").write_text("login template")
        (self.root / "shell.socket").write_text("socket")
        units.remove_units(("shell.socket", "shell@.service"), unit_dir=str(self.root))
        self.assertFalse((self.root / "shell@.service").exists())
        self.assertFalse((self.root / "shell.socket").exists())
        self.assertIn(["systemctl", "stop", "shell.socket"], self.commands)
        self.assertFalse(any("shell@.service" in command for command in self.commands))

    def test_command_failures_restore_content_mode_and_state(self):
        for failure in (["systemd-analyze", "verify"], ["systemctl", "daemon-reload"], ["systemctl", "enable"], ["systemctl", "restart"]):
            for active, enabled in (("active", "enabled"), ("inactive", "disabled"), ("active", "enabled-runtime")):
                with self.subTest(failure=failure, active=active, enabled=enabled):
                    self.failure = failure
                    self.active, self.enabled = active, enabled
                    with self.assertRaises(subprocess.CalledProcessError):
                        self.replace()
                    self.assertEqual(self.path.read_text(), "old unit")
                    self.assertEqual(self.path.stat().st_mode & 0o777, 0o640)
                    self.assertEqual((self.active, self.enabled), (active, enabled))

    def test_live_write_failure_after_rename_restores_old_bytes(self):
        original = units.write_text_atomic
        failed = False

        def write(path, content, **kwargs):
            nonlocal failed
            original(path, content, **kwargs)
            if path == str(self.path) and not failed:
                failed = True
                raise OSError("directory fsync failed")

        with patch.object(units, "write_text_atomic", side_effect=write), self.assertRaises(OSError):
            self.replace()
        self.assertEqual(self.path.read_text(), "old unit")

    def test_failed_rollback_retains_backup_and_blocks_retry(self):
        with patch.object(units, "_command", side_effect=lambda *args: (_ for _ in ()).throw(OSError()) if args[:2] == ("systemctl", "daemon-reload") else self.run_command(list(args)).stdout):
            with self.assertRaisesRegex(RuntimeError, "needs recovery"):
                self.replace()
        marker = json.loads((self.root / ".basaltwater-unit-operation.json").read_text())
        backup = Path(marker["context"]["backup_dir"]) / "previous.json"
        self.assertEqual(json.loads(backup.read_text())["units"]["demo.timer"]["content"], "old unit")
        with self.assertRaisesRegex(ValueError, "Unfinished"):
            self.replace()

    def test_staging_failure_does_not_change_live_unit(self):
        with patch.object(units, "write_text_atomic", side_effect=OSError("disk full")), self.assertRaises(OSError):
            self.replace()
        self.assertEqual(self.path.read_text(), "old unit")
        self.assertFalse(any(command[1] in {"enable", "restart", "daemon-reload"} for command in self.commands))

    def test_post_activation_verification_failure_restores_old_state(self):
        original = units.inspect_unit_state
        calls = 0

        def state(name):
            nonlocal calls
            calls += 1
            if calls == 2:
                return {"LoadState": "loaded", "ActiveState": "failed", "UnitFileState": "enabled"}
            return original(name)

        with patch.object(units, "inspect_unit_state", side_effect=state), self.assertRaisesRegex(RuntimeError, "verification"):
            self.replace()
        self.assertEqual(self.path.read_text(), "old unit")
        self.assertEqual((self.active, self.enabled), ("active", "enabled"))

    def test_multi_unit_write_failure_restores_pair_without_restarting_oneshot(self):
        service = self.root / "demo.service"
        service.write_text("old service")
        original = units.write_text_atomic
        failed = False

        def write(path, content, **kwargs):
            nonlocal failed
            if path == str(self.path) and not failed:
                failed = True
                raise OSError("disk full")
            original(path, content, **kwargs)

        with patch.object(units, "write_text_atomic", side_effect=write), self.assertRaises(OSError):
            units.replace_units({"demo.service": "new service", "demo.timer": "new timer"}, activate=("demo.timer",), unit_dir=str(self.root))
        self.assertEqual(service.read_text(), "old service")
        self.assertEqual(self.path.read_text(), "old unit")
        self.assertFalse(any("demo.service" in command for command in self.commands))

    def test_symlink_old_unit_is_rejected_without_following(self):
        self.path.unlink()
        self.path.symlink_to(self.root / "unrelated")
        with self.assertRaises(OSError):
            self.replace()
        self.assertFalse((self.root / "unrelated").exists())
        self.assertEqual(self.commands, [])

    def test_cleanup_failure_does_not_reject_successful_activation(self):
        with patch.object(units.shutil, "rmtree", side_effect=OSError("busy")):
            self.replace()
        self.assertEqual(self.path.read_text(), "new unit")
        self.assertFalse((self.root / ".basaltwater-unit-operation.json").exists())
        self.assertEqual(len(list(self.root.glob(".basaltwater-units-*"))), 1)

    def test_cleanup_failure_does_not_mask_validation_failure(self):
        self.failure = ["systemd-analyze", "verify"]
        with patch.object(units.shutil, "rmtree", side_effect=OSError("busy")):
            with self.assertRaises(subprocess.CalledProcessError):
                self.replace()
        self.assertEqual(self.path.read_text(), "old unit")

    def test_failed_marker_completion_retains_recovery_snapshot(self):
        for validation_failure in (False, True):
            with self.subTest(validation_failure=validation_failure):
                if validation_failure:
                    self.failure = ["systemd-analyze", "verify"]
                with patch.object(units.OperationStateStore, "complete", side_effect=OSError("result storage failed")):
                    with self.assertRaises(units.UnitRecoveryError) as error:
                        self.replace()
                self.assertIsInstance(error.exception.__cause__, OSError)
                self.assertEqual(str(error.exception.__cause__), "result storage failed")
                store = units.OperationStateStore(str(self.root / ".basaltwater-unit-operation.json"))
                record = store.load()
                snapshot = Path(record.context["backup_dir"]) / "previous.json"
                self.assertTrue(snapshot.is_file())
                self.assertEqual(json.loads(snapshot.read_text())["units"]["demo.timer"]["content"], "old unit")
                with self.assertRaisesRegex(ValueError, "Unfinished"):
                    self.replace()
                store.complete(record.operation_id, outcome="rolled_back")

    def test_failed_rollback_reload_cannot_restart_cached_new_unit(self):
        self.failure = ["systemctl", "restart"]
        reloads = 0

        def command(*args):
            nonlocal reloads
            if args == ("systemctl", "daemon-reload"):
                reloads += 1
                if reloads == 2:
                    raise OSError("restore reload failed")
            return self.run_command(list(args)).stdout

        with patch.object(units, "_command", side_effect=command):
            with self.assertRaisesRegex(RuntimeError, "needs recovery"):
                self.replace()
        self.assertEqual(self.path.read_text(), "old unit")
        self.assertEqual(self.commands.count(["systemctl", "restart", "demo.timer"]), 1)
        self.assertEqual(self.active, "inactive")

    def test_failed_file_restoration_cannot_restart_unrestored_unit(self):
        self.failure = ["systemctl", "restart"]
        original = units.write_text_atomic

        def write(path, content, **kwargs):
            if path == str(self.path) and content == "old unit":
                raise OSError("restore write failed")
            original(path, content, **kwargs)

        with patch.object(units, "write_text_atomic", side_effect=write):
            with self.assertRaisesRegex(RuntimeError, "needs recovery"):
                self.replace()
        self.assertEqual(self.path.read_text(), "new unit")
        self.assertEqual(self.commands.count(["systemctl", "restart", "demo.timer"]), 1)
        self.assertEqual(self.active, "inactive")

    def test_failed_oneshot_restoration_keeps_its_timer_stopped(self):
        service = self.root / "demo.service"
        service.write_text("old service")
        self.failure = ["systemctl", "restart"]
        original = units.write_text_atomic

        def write(path, content, **kwargs):
            if path == str(service) and content == "old service":
                raise OSError("service restoration failed")
            original(path, content, **kwargs)

        with patch.object(units, "write_text_atomic", side_effect=write):
            with self.assertRaises(units.UnitRecoveryError):
                units.replace_units(
                    {"demo.service": "new service", "demo.timer": "new timer"},
                    activate=("demo.timer",), unit_dir=str(self.root),
                )
        self.assertEqual(self.path.read_text(), "old unit")
        self.assertEqual(service.read_text(), "new service")
        self.assertEqual(self.commands.count(["systemctl", "restart", "demo.timer"]), 1)
        self.assertEqual(self.active, "inactive")


class TestUnitRemoval(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.names = ("demo.timer", "demo.path", "demo.service")
        self.previous = {
            "demo.timer": ("active", "enabled-runtime"),
            "demo.path": ("inactive", "disabled"),
            "demo.service": ("active", "static"),
        }
        self.states = {name: list(state) for name, state in self.previous.items()}
        for name in self.names:
            (self.root / name).write_text(f"old {name}")
            (self.root / name).chmod(0o640)
        self.commands = []
        self.failure = None
        runner = patch.object(units, "run", side_effect=self.run_command)
        runner.start()
        self.addCleanup(runner.stop)
        dry = patch.object(units, "is_dry_run", return_value=False)
        dry.start()
        self.addCleanup(dry.stop)

    def run_command(self, command, **kwargs):
        self.commands.append(command)
        if command == self.failure:
            self.failure = None
            raise subprocess.CalledProcessError(1, command)
        output = ""
        if command[0] == "systemctl" and command[1] != "daemon-reload":
            name = command[2] if command[1] == "show" else command[-1]
            active, enabled = self.states[name]
            if command[1] == "show":
                present = (self.root / name).exists()
                load = "loaded" if present else "not-found"
                output = f"LoadState={load}\nActiveState={active}\nUnitFileState={enabled if present else ''}\n"
            elif command[1] == "stop":
                self.states[name][0] = "inactive"
            elif command[1] == "restart":
                self.states[name][0] = "active"
            elif command[1] == "enable":
                self.states[name][1] = "enabled-runtime" if "--runtime" in command else "enabled"
            elif command[1] == "disable":
                self.states[name][1] = "disabled"
        return subprocess.CompletedProcess(command, 0, output, "")

    def remove(self, *, prepare=None):
        units.remove_units(self.names, unit_dir=str(self.root), prepare=prepare)

    def assert_restored(self):
        for name in self.names:
            self.assertEqual((self.root / name).read_text(), f"old {name}")
            self.assertEqual((self.root / name).stat().st_mode & 0o777, 0o640)
            self.assertEqual(tuple(self.states[name]), self.previous[name])
        self.assertFalse((self.root / ".basaltwater-unit-operation.json").exists())

    def test_removal_stops_group_before_deleting_and_skips_static_disable(self):
        original = units.remove_file_durable

        def prepare():
            for name in self.names:
                self.assertIn(["systemctl", "stop", name], self.commands)
                self.assertEqual(self.states[name][0], "inactive")
                self.assertNotIn(self.states[name][1], {"enabled", "enabled-runtime"})
                self.assertEqual((self.root / name).read_text(), f"old {name}")
            self.assertIn(["systemctl", "disable", "--runtime", "demo.timer"], self.commands)

        callback = Mock(side_effect=prepare)

        def remove(path):
            if path == str(self.root / self.names[0]):
                callback.assert_called_once_with()
                self.assertTrue(all(state[0] == "inactive" for state in self.states.values()))
                self.assertTrue(all((self.root / name).exists() for name in self.names))
            original(path)

        with patch.object(units, "remove_file_durable", side_effect=remove):
            self.remove(prepare=callback)
        callback.assert_called_once_with()
        self.assertTrue(all(not (self.root / name).exists() for name in self.names))
        self.assertIn(["systemctl", "disable", "--runtime", "demo.timer"], self.commands)
        self.assertFalse(any(command[1] == "disable" and command[-1] in {"demo.service", "demo.path"} for command in self.commands))
        result = json.loads((self.root / ".basaltwater-unit-operation.json.last.json").read_text())
        self.assertEqual(result["outcome"], "succeeded")
        self.assertEqual(result["operation"]["operation_type"], "unit-removal")
        self.assertIn("removing", result["operation"]["phases"])

    def test_prepare_failure_after_successful_stop_restores_group_and_propagates(self):
        original = self.run_command
        effect = self.root / "callback-effect"

        def command(args, **kwargs):
            result = original(args, **kwargs)
            if args == ["systemctl", "stop", "demo.service"]:
                # ExecStopPost can fail despite systemctl stop returning zero.
                self.states["demo.service"][0] = "failed"
            return result

        def prepare():
            self.assertEqual(self.states["demo.service"][0], "failed")
            effect.write_text("teardown attempted")
            raise RuntimeError("session teardown failed")

        callback = Mock(side_effect=prepare)
        with patch.object(units, "run", side_effect=command), patch.object(
            units, "remove_file_durable", wraps=units.remove_file_durable,
        ) as unlink:
            with self.assertRaisesRegex(RuntimeError, "session teardown failed"):
                self.remove(prepare=callback)
        callback.assert_called_once_with()
        self.assertFalse(any(
            call.args[0] in {str(self.root / name) for name in self.names}
            for call in unlink.call_args_list
        ))
        self.assert_restored()
        self.assertEqual(effect.read_text(), "teardown attempted")
        result = json.loads((self.root / ".basaltwater-unit-operation.json.last.json").read_text())
        self.assertEqual(result["outcome"], "rolled_back")

    def test_removal_and_rollback_handle_persistent_and_runtime_enablement(self):
        self.previous["demo.timer"] = ("active", "enabled")
        self.states["demo.timer"] = ["active", "enabled"]
        runtime_enabled = True
        marker = self.root / ".basaltwater-unit-operation.json"

        def command(args, **kwargs):
            nonlocal runtime_enabled
            result = self.run_command(args, **kwargs)
            if args[:3] == ["systemctl", "show", "demo.timer"] and runtime_enabled:
                # systemd only reports runtime links once persistent links are gone.
                result.stdout = result.stdout.replace("UnitFileState=disabled", "UnitFileState=enabled-runtime")
            elif args == ["systemctl", "disable", "--runtime", "demo.timer"]:
                context = json.loads(marker.read_text())["context"]
                self.assertEqual(context["also_runtime_enabled"], ["demo.timer"])
                runtime_enabled = False
            elif args == ["systemctl", "enable", "--runtime", "demo.timer"]:
                self.states["demo.timer"][1] = "enabled"
                runtime_enabled = True
            return result

        def prepare():
            self.assertFalse(runtime_enabled)
            self.assertEqual(self.states["demo.timer"], ["inactive", "disabled"])
            raise OSError("preparation failed")

        with patch.object(units, "run", side_effect=command):
            with self.assertRaisesRegex(OSError, "preparation failed"):
                self.remove(prepare=prepare)
            self.assert_restored()
            self.assertTrue(runtime_enabled)
            self.remove()

        self.assertFalse(runtime_enabled)
        self.assertTrue(all(not (self.root / name).exists() for name in self.names))

    def test_not_found_active_service_stops_before_removal_preparation(self):
        original = self.run_command

        def command(args, **kwargs):
            result = original(args, **kwargs)
            if args[:3] == ["systemctl", "show", "demo.service"]:
                result.stdout = result.stdout.replace("LoadState=loaded", "LoadState=not-found")
            return result

        def prepare():
            self.assertIn(["systemctl", "stop", "demo.service"], self.commands)
            self.assertEqual(self.states["demo.service"][0], "inactive")
            self.assertTrue((self.root / "demo.service").exists())

        with patch.object(units, "run", side_effect=command):
            self.remove(prepare=prepare)
        self.assertFalse((self.root / "demo.service").exists())

    def test_stop_disable_and_reload_failures_restore_entire_group(self):
        for failure in (
            ["systemctl", "stop", "demo.service"],
            ["systemctl", "disable", "--runtime", "demo.timer"],
            ["systemctl", "daemon-reload"],
        ):
            with self.subTest(failure=failure):
                self.commands.clear()
                self.failure = failure
                with self.assertRaises(subprocess.CalledProcessError):
                    self.remove()
                self.assert_restored()
                if failure[1] != "disable":
                    self.assertLess(
                        self.commands.index(["systemctl", "restart", "demo.service"]),
                        self.commands.index(["systemctl", "restart", "demo.timer"]),
                    )

    def test_durable_unlink_error_after_deletion_restores_group(self):
        original = units.remove_file_durable

        def remove(path):
            original(path)
            if path == str(self.root / "demo.path"):
                raise OSError("directory sync failed after unlink")

        with patch.object(units, "remove_file_durable", side_effect=remove):
            with self.assertRaisesRegex(OSError, "sync failed"):
                self.remove()
        self.assert_restored()

    def test_stop_timeout_after_effect_restores_running_state(self):
        original = self.run_command
        timed_out = False

        def command(args, **kwargs):
            nonlocal timed_out
            result = original(args, **kwargs)
            if args == ["systemctl", "stop", "demo.service"] and not timed_out:
                timed_out = True
                raise subprocess.TimeoutExpired(args, 120)
            return result

        with patch.object(units, "run", side_effect=command):
            with self.assertRaises(subprocess.TimeoutExpired):
                self.remove()
        self.assert_restored()

    def test_failed_service_restore_keeps_activators_stopped(self):
        self.failure = ["systemctl", "daemon-reload"]
        original = units.write_text_atomic

        def write(path, content, **kwargs):
            if path == str(self.root / "demo.service"):
                raise OSError("service restoration failed")
            original(path, content, **kwargs)

        with patch.object(units, "write_text_atomic", side_effect=write):
            with self.assertRaises(units.UnitRecoveryError):
                self.remove()
        self.assertEqual((self.root / "demo.timer").read_text(), "old demo.timer")
        self.assertFalse((self.root / "demo.service").exists())
        self.assertTrue(all(state[0] == "inactive" for state in self.states.values()))
        self.assertFalse(any(command[:2] == ["systemctl", "restart"] for command in self.commands))

    def test_unreached_activators_are_quiesced_when_definition_restore_fails(self):
        original = units.write_text_atomic
        for failure in ("publication", "activation"):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                self.root = root
                self.commands.clear()
                self.states = {name: ["active", "enabled"] for name in self.names}
                for name in self.names:
                    (root / name).write_text(f"old {name}")
                self.failure = ["systemctl", "restart", "demo.timer"] if failure == "activation" else None
                failed = False

                def write(path, content, **kwargs):
                    nonlocal failed
                    if path == str(root / "demo.timer") and failure == "publication" and not failed:
                        failed = True
                        raise OSError("timer publication failed")
                    if path == str(root / "demo.service") and content == "old demo.service":
                        raise OSError("service restoration failed")
                    original(path, content, **kwargs)

                with patch.object(units, "write_text_atomic", side_effect=write):
                    with self.assertRaises(units.UnitRecoveryError) as error:
                        units.replace_units(
                            {name: f"new {name}" for name in reversed(self.names)},
                            activate=("demo.timer", "demo.path"), unit_dir=directory,
                        )
                for name in ("demo.timer", "demo.path"):
                    self.assertIn(["systemctl", "stop", name], self.commands)
                    self.assertEqual(self.states[name], ["inactive", "disabled"])
                self.assertNotIn(["systemctl", "restart", "demo.path"], self.commands)
                self.assertEqual((root / "demo.service").read_text(), "new demo.service")
                self.assertTrue(Path(error.exception.marker_path).is_file())
                self.assertTrue((Path(error.exception.backup_dir) / "previous.json").is_file())

    def test_failed_publication_before_new_activator_exists_restores_cleanly(self):
        timer = self.root / "demo.timer"
        timer.unlink()
        self.states["demo.timer"] = ["inactive", ""]
        writer = units.write_text_atomic
        command = self.run_command
        failed = False

        def write(path, content, **kwargs):
            nonlocal failed
            writer(path, content, **kwargs)
            if path == str(self.root / "demo.service") and not failed:
                failed = True
                raise OSError("publication fsync failed")

        def run(args, **kwargs):
            if args[:2] == ["systemctl", "stop"] and not (self.root / args[-1]).exists():
                raise subprocess.CalledProcessError(5, args)
            return command(args, **kwargs)

        with patch.object(units, "write_text_atomic", side_effect=write), patch.object(
            units, "run", side_effect=run,
        ), self.assertRaisesRegex(OSError, "publication fsync failed"):
            units.replace_units(
                {"demo.service": "new service", "demo.timer": "new timer"},
                activate=("demo.timer",), unit_dir=str(self.root),
            )
        self.assertEqual((self.root / "demo.service").read_text(), "old demo.service")
        self.assertFalse(timer.exists())
        self.assertFalse((self.root / ".basaltwater-unit-operation.json").exists())

    def test_ineffective_stop_or_disable_fails_before_any_file_deletion(self):
        original = self.run_command
        for ineffective in ("stop", "disable"):
            with self.subTest(ineffective=ineffective):
                ignored = False

                def once(args, **kwargs):
                    nonlocal ignored
                    if not ignored and args[1] == ineffective and args[-1] == "demo.timer":
                        ignored = True
                        return subprocess.CompletedProcess(args, 0, "", "")
                    return original(args, **kwargs)

                with patch.object(units, "run", side_effect=once), patch.object(
                    units, "remove_file_durable", wraps=units.remove_file_durable,
                ) as unlink:
                    with self.assertRaisesRegex(RuntimeError, "verification"):
                        self.remove()
                self.assertFalse(any(
                    call.args[0] in {str(self.root / name) for name in self.names}
                    for call in unlink.call_args_list
                ))
                self.assert_restored()

    def test_missing_managed_files_leave_vendor_units_alone(self):
        for name in self.names:
            (self.root / name).unlink()
        callback = Mock()
        self.remove(prepare=callback)
        callback.assert_not_called()
        self.assertEqual(self.commands, [])

    def test_recovery_guard_blocks_removal_and_replacement(self):
        self.failure = ["systemctl", "stop", "demo.service"]
        with patch.object(units, "write_text_atomic", side_effect=OSError("restore write failed")):
            with self.assertRaises(units.UnitRecoveryError) as error:
                self.remove()
        snapshot = Path(error.exception.backup_dir) / "previous.json"
        self.assertEqual(json.loads(snapshot.read_text())["states"]["demo.timer"]["UnitFileState"], "enabled-runtime")
        self.assertFalse(any(command[:2] == ["systemctl", "restart"] for command in self.commands))
        for operation in (self.remove, lambda: units.replace_units({"demo.timer": "new"}, activate=(), unit_dir=str(self.root))):
            with self.assertRaisesRegex(ValueError, "Unfinished"):
                operation()

    def test_failed_finalization_retains_snapshot_even_after_restoration(self):
        with patch.object(units.OperationStateStore, "complete", side_effect=OSError("result write failed")):
            with self.assertRaises(units.UnitRecoveryError) as error:
                self.remove()
        self.assertTrue((Path(error.exception.backup_dir) / "previous.json").is_file())
        for name in self.names:
            self.assertEqual((self.root / name).read_text(), f"old {name}")
            self.assertEqual(tuple(self.states[name]), self.previous[name])
        self.assertTrue(Path(error.exception.marker_path).exists())

    def test_unsafe_files_are_rejected_before_stopping_any_unit(self):
        path = self.root / "demo.path"
        for kind in ("symlink", "fifo", "hardlink"):
            with self.subTest(kind=kind):
                path.unlink()
                if kind == "symlink":
                    path.symlink_to(self.root / "demo.service")
                elif kind == "fifo":
                    os.mkfifo(path)
                else:
                    os.link(self.root / "demo.service", path)
                with self.assertRaises((OSError, ValueError)):
                    self.remove()
                self.assertEqual(self.commands, [])

    def test_dry_run_creates_no_marker_and_changes_no_units(self):
        callback = Mock()
        with patch.object(units, "is_dry_run", return_value=True):
            self.remove(prepare=callback)
        callback.assert_not_called()
        self.assert_restored()
        self.assertEqual(self.commands, [])
        self.assertFalse(list(self.root.glob(".basaltwater-*")))

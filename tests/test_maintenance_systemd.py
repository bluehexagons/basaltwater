"""Tests for shared recurring-maintenance systemd provisioning."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from lib.maintenance_systemd import configure_maintenance_timer
from lib.config import SetupConfig
from lib import user_rename
from common import common_steps, storage_maintenance_steps
from security import security_steps


class TestConfigureMaintenanceTimer(unittest.TestCase):
    def test_writes_hardened_units_and_verifies_timer(self):
        with tempfile.TemporaryDirectory() as unit_dir, patch(
            "lib.maintenance_systemd.SYSTEMD_DIR", unit_dir
        ), patch("lib.maintenance_systemd.replace_units") as mock_run:

            configured = configure_maintenance_timer(
                service_name="auto-update-test",
                service_desc="Auto-update test runtime",
                timer_desc="Auto-update test runtime weekly",
                script_path="/opt/basaltwater/test/update.py",
                schedule="Sun *-*-* 03:00:00",
                check_name="Test runtime",
                user="test-user",
                environment={"UPDATE_POLICY": 'safe"value'},
            )

            self.assertTrue(configured)
            service_content = mock_run.call_args.args[0]["auto-update-test.service"]
            timer_content = mock_run.call_args.args[0]["auto-update-test.timer"]

        self.assertIn("Wants=network-online.target", service_content)
        self.assertIn("After=network-online.target", service_content)
        self.assertIn("TimeoutStartSec=4h", service_content)
        self.assertIn("User=test-user", service_content)
        self.assertIn('Environment="UPDATE_POLICY=safe\\"value"', service_content)
        self.assertIn("Persistent=true", timer_content)
        self.assertIn("AccuracySec=1min", timer_content)
        self.assertIn("RandomizedDelaySec=30min", timer_content)
        self.assertEqual(mock_run.call_args.kwargs["activate"], ("auto-update-test.timer",))
        self.assertTrue(mock_run.call_args.kwargs["preserve_unchanged"])

    def test_skips_when_prerequisite_is_missing(self):
        with tempfile.TemporaryDirectory() as unit_dir, patch(
            "lib.maintenance_systemd.SYSTEMD_DIR", unit_dir
        ), patch("lib.maintenance_systemd.replace_units") as mock_run:
            configured = configure_maintenance_timer(
                service_name="auto-update-test",
                service_desc="Auto-update test runtime",
                timer_desc="Auto-update test runtime weekly",
                script_path="/opt/basaltwater/test/update.py",
                schedule="weekly",
                check_name="Test runtime",
                check_path="/missing/test-runtime",
            )

            self.assertTrue(configured)
            self.assertEqual(os.listdir(unit_dir), [])
            mock_run.assert_not_called()

    def test_reports_daemon_reload_failure_without_disabling_existing_timer(self):
        with tempfile.TemporaryDirectory() as unit_dir, patch(
            "lib.maintenance_systemd.SYSTEMD_DIR", unit_dir
        ), patch("lib.maintenance_systemd.replace_units") as mock_run:
            mock_run.side_effect = RuntimeError("activation failed; restored")

            configured = configure_maintenance_timer(
                service_name="auto-update-test",
                service_desc="Auto-update test runtime",
                timer_desc="Auto-update test runtime weekly",
                script_path="/opt/basaltwater/test/update.py",
                schedule="weekly",
                check_name="Test runtime",
            )

        self.assertFalse(configured)
        mock_run.assert_called_once()

    def test_rejects_injected_unit_values(self):
        with self.assertRaisesRegex(ValueError, "control characters"):
            configure_maintenance_timer(
                service_name="auto-update-test",
                service_desc="Auto-update test runtime\nExecStart=/bin/false",
                timer_desc="Auto-update test runtime weekly",
                script_path="/opt/basaltwater/test/update.py",
                schedule="weekly",
                check_name="Test runtime",
            )

    def test_supports_boot_and_calendar_triggers_without_network_dependency(self):
        with tempfile.TemporaryDirectory() as unit_dir, patch(
            "lib.maintenance_systemd.SYSTEMD_DIR", unit_dir
        ), patch("lib.maintenance_systemd.replace_units") as mock_run:
            configured = configure_maintenance_timer(
                service_name="restart-check",
                service_desc="Restart check",
                timer_desc="Restart check timer",
                script_path="/opt/basaltwater/check.py",
                schedule="daily",
                on_boot_sec="30min",
                check_name="Restart",
                network_online=False,
            )
            service_content = mock_run.call_args.args[0]["restart-check.service"]
            timer_content = mock_run.call_args.args[0]["restart-check.timer"]

        self.assertTrue(configured)
        self.assertNotIn("network-online.target", service_content)
        self.assertIn("OnBootSec=30min", timer_content)
        self.assertIn("OnCalendar=daily", timer_content)

    def test_sandboxes_user_service_with_bounded_writable_path(self):
        with tempfile.TemporaryDirectory() as unit_dir, patch(
            "lib.maintenance_systemd.SYSTEMD_DIR", unit_dir
        ), patch("lib.maintenance_systemd.replace_units") as mock_run:
            configured = configure_maintenance_timer(
                service_name="credential-check",
                service_desc="Credential check",
                timer_desc="Credential check timer",
                script_path="/opt/basaltwater/check.py",
                schedule="daily",
                check_name="Credential",
                user="agent",
                sandbox_user_service=True,
                writable_paths=("/home/agent/.config/tool",),
            )
            service_content = mock_run.call_args.args[0]["credential-check.service"]

        self.assertTrue(configured)
        self.assertIn("User=agent", service_content)
        self.assertIn("UMask=0077", service_content)
        self.assertIn("NoNewPrivileges=true", service_content)
        self.assertIn("ProtectSystem=strict", service_content)
        self.assertIn("ProtectHome=read-only", service_content)
        self.assertIn(
            'ReadWritePaths="-/home/agent/.config/tool"',
            service_content,
        )

    def test_every_service_saves_its_result_as_root_without_affecting_the_job(self):
        for options in ({}, {"user": "agent", "sandbox_user_service": True}):
            with self.subTest(options=options), patch("lib.maintenance_systemd.replace_units") as replace:
                self.assertTrue(configure_maintenance_timer(
                    service_name="auto-update-test", service_desc="Test", timer_desc="Test daily",
                    script_path="/opt/basaltwater/check.py", schedule="daily", check_name="Test", **options,
                ))
            lines = replace.call_args.args[0]["auto-update-test.service"].splitlines()
            self.assertIn("Environment=BASALTWATER_MAINTENANCE_UNIT=auto-update-test", lines)
            self.assertIn("ExecStopPost=-+/usr/bin/python3 -I "
                          "/opt/basaltwater/common/service_tools/record_maintenance_result.py auto-update-test", lines)
            self.assertLess(lines.index("[Service]"), lines.index("Environment=BASALTWATER_MAINTENANCE_UNIT=auto-update-test"))

    def test_preserves_literal_environment_and_paths(self):
        with patch("lib.maintenance_systemd.replace_units") as replace:
            self.assertTrue(configure_maintenance_timer(
                service_name="literal-path-check",
                service_desc="Literal path check",
                timer_desc="Literal path check daily",
                script_path='/opt/tool %h/$HOME/with\\backslash/and "quote".py',
                schedule="daily",
                check_name="Literal path",
                user="agent",
                environment={"DATA": 'https://example.test/a%20b?q="value"\\$HOME'},
                sandbox_user_service=True,
                writable_paths=("/home/literal%h/with space/and'quote\\data",),
            ))
        content = replace.call_args.args[0]["literal-path-check.service"]
        self.assertIn(
            'Environment="DATA=https://example.test/a%%20b?q=\\"value\\"\\\\$HOME"\n', content,
        )
        self.assertIn(
            'ExecStart=/usr/bin/python3 "/opt/tool %%h/$$HOME/with\\\\backslash/and \\"quote\\".py"\n',
            content,
        )
        self.assertIn(
            'ReadWritePaths="-/home/literal%%h/with space/and\'quote\\\\data"\n', content,
        )

    def test_isolated_python_and_script_arguments_are_literal_words(self):
        with patch("lib.maintenance_systemd.replace_units") as replace:
            self.assertTrue(configure_maintenance_timer(
                service_name="literal-arguments", service_desc="Literal arguments",
                timer_desc="Literal arguments daily", schedule="daily", check_name="Literal",
                script_path="/opt/basaltwater/check.py", isolated_python=True,
                script_args=("--user", "agent", 'space $HOME %h \\"quote"'),
            ))
        content = replace.call_args.args[0]["literal-arguments.service"]
        self.assertIn(
            'ExecStart=/usr/bin/python3 -I "/opt/basaltwater/check.py" "--user" "agent" '
            '"space $$HOME %%h \\\\\\"quote\\""\n', content,
        )

    def test_rejects_invalid_arguments_before_replacing_units(self):
        for settings in (
            {"script_args": "--user agent"}, {"script_args": ["--user", "agent"]},
            *({"script_args": (value,)} for value in (None, 12, "", "a\nb", "a\rb", "a\0b", "a\tb", "a\x7fb")),
            {"isolated_python": "true"},
        ):
            with self.subTest(settings=settings), patch("lib.maintenance_systemd.replace_units") as replace:
                with self.assertRaises(ValueError):
                    configure_maintenance_timer(
                        service_name="bad-arguments", service_desc="Arguments",
                        timer_desc="Daily", schedule="daily", check_name="Arguments",
                        script_path="/opt/basaltwater/check.py", **settings,
                    )
                replace.assert_not_called()

    def test_account_rename_updates_explicit_launcher_user_and_timer_companion(self):
        with tempfile.TemporaryDirectory() as unit_dir, patch(
            "lib.maintenance_systemd.replace_units"
        ) as replace:
            configure_maintenance_timer(
                service_name="user-cache-maintenance", service_desc="User cache",
                timer_desc="User cache daily", schedule="daily", check_name="User cache",
                script_path="/opt/basaltwater/common/service_tools/user_cache_launcher.py",
                script_args=("--user", "olduser"), isolated_python=True,
            )
            for name, content in replace.call_args.args[0].items():
                with open(os.path.join(unit_dir, name), "w", encoding="utf-8") as stream:
                    stream.write(content)
            with patch.object(user_rename, "SYSTEMD_DIR", unit_dir), patch.object(user_rename.os, "chown"):
                managed, unmanaged = user_rename._managed_unit_files("olduser", "/home/olduser")
                self.assertEqual(unmanaged, [])
                self.assertEqual(len(managed), 2)
                manifest = {"old_username": "olduser", "new_username": "newuser",
                            "managed_units": [{"path": path} for path in managed]}
                user_rename._rewrite_managed_units(manifest, "/home/olduser", "/home/newuser")
            with open(os.path.join(unit_dir, "user-cache-maintenance.service"), encoding="utf-8") as stream:
                content = stream.read()
        self.assertIn('"--user" "newuser"', content)
        self.assertNotIn("olduser", content)

    def test_account_rename_updates_generated_storage_maintenance_account(self):
        config = SetupConfig("example.test", "olduser", "server_lite")
        with patch("lib.maintenance_systemd.replace_units") as replace:
            storage_maintenance_steps.configure_storage_maintenance(config)
        units = replace.call_args.args[0]

        with tempfile.TemporaryDirectory() as unit_dir:
            for name, content in units.items():
                (Path(unit_dir) / name).write_text(content, encoding="utf-8")
            with patch.object(user_rename, "SYSTEMD_DIR", unit_dir), patch.object(user_rename.os, "chown"):
                managed, unmanaged = user_rename._managed_unit_files("olduser", "/home/olduser")
                self.assertEqual(unmanaged, [])
                self.assertEqual({Path(path).name for path in managed}, set(units))
                manifest = {"old_username": "olduser", "new_username": "newuser",
                            "managed_units": [{"path": path} for path in managed]}
                user_rename._rewrite_managed_units(manifest, "/home/olduser", "/home/newuser")
            service = (Path(unit_dir) / "basaltwater-storage.service").read_text(encoding="utf-8")
            timer = (Path(unit_dir) / "basaltwater-storage.timer").read_text(encoding="utf-8")

        self.assertIn('"--account" "newuser"', service)
        self.assertNotIn("olduser", service)
        self.assertEqual(timer, units["basaltwater-storage.timer"])


class TestMaintenanceTimerCallers(unittest.TestCase):
    def test_optional_update_timer_failures_reach_setup(self):
        config = SetupConfig("example.test", "agent", "server_web")
        for configure, name in ((common_steps.configure_auto_update_uv, "uv"),
                                (common_steps.configure_auto_update_gogs, "Gogs")):
            with (
                self.subTest(name=name),
                patch.object(common_steps, "get_user_home", return_value="/home/agent"),
                patch("lib.maintenance_systemd.os.path.exists", return_value=True),
                patch("lib.maintenance_systemd.is_dry_run", return_value=False),
                patch("lib.maintenance_systemd.replace_units", side_effect=RuntimeError("activation failed; restored")) as replace,
            ):
                with self.assertRaisesRegex(RuntimeError, name + " auto-update timer failed verification"):
                    configure(config)
                replace.assert_called_once()

    def test_optional_update_missing_prerequisites_and_dry_runs_remain_skips(self):
        config = SetupConfig("example.test", "agent", "server_web")
        for configure in (common_steps.configure_auto_update_uv, common_steps.configure_auto_update_gogs):
            for installed, dry_run in ((False, False), (True, True)):
                with (
                    self.subTest(configure=configure.__name__, installed=installed, dry_run=dry_run),
                    patch.object(common_steps, "get_user_home", return_value="/home/agent"),
                    patch("lib.maintenance_systemd.os.path.exists", return_value=installed),
                    patch("lib.maintenance_systemd.is_dry_run", return_value=dry_run),
                    patch("lib.maintenance_systemd.replace_units") as replace,
                ):
                    configure(config)
                    replace.assert_not_called()

    def test_lxc_restart_timer_is_installed_without_kernel_hook_even_when_policy_disabled(self):
        config = SetupConfig("example.test", "agent", "server_web", machine_type="unprivileged",
                             auto_restart=False, auto_restart_force_days=0)
        with (
            patch("lib.machine_state.get_machine_type", return_value="unprivileged"),
            patch.object(security_steps, "is_dry_run", return_value=False),
            patch("lib.maintenance_systemd.is_dry_run", return_value=False),
            patch("lib.maintenance_systemd.replace_units") as replace,
            patch.object(security_steps, "install_kernel_restart_hook") as hook,
        ):
            security_steps.configure_auto_restart(config)
        hook.assert_not_called()
        self.assertEqual(replace.call_args.kwargs["activate"], ("auto-restart-if-needed.timer",))
        timer = replace.call_args.args[0]["auto-restart-if-needed.timer"]
        self.assertIn("OnCalendar=*-*-* 02:00:00", timer)
        self.assertIn("OnBootSec=30min", timer)

    def test_restart_timer_failure_propagates_in_lxc(self):
        with (
            patch("lib.machine_state.get_machine_type", return_value="unprivileged"),
            patch.object(security_steps, "is_dry_run", return_value=False),
            patch("lib.maintenance_systemd.is_dry_run", return_value=False),
            patch("lib.maintenance_systemd.replace_units", side_effect=RuntimeError("restored previous timer")),
            patch.object(security_steps, "install_kernel_restart_hook") as hook,
        ):
            with self.assertRaisesRegex(RuntimeError, "Automatic restart timer failed verification"):
                security_steps.configure_auto_restart(SetupConfig("example.test", "agent", "server_web"))
        hook.assert_not_called()

    def test_restart_capability_and_dry_run_boundaries(self):
        for machine, dry_run in (("oci", False), ("wsl", False), ("vm", True), ("vm", False)):
            with (
                self.subTest(machine=machine, dry_run=dry_run),
                patch("lib.machine_state.get_machine_type", return_value=machine),
                patch.object(security_steps, "is_dry_run", return_value=dry_run),
                patch.object(security_steps, "configure_maintenance_timer", return_value=True) as timer,
                patch.object(security_steps, "install_kernel_restart_hook") as hook,
            ):
                security_steps.configure_auto_restart(SetupConfig("example.test", "agent", "server_web"))
                self.assertEqual(timer.call_count, int(machine == "vm"))
                self.assertEqual(hook.call_count, int(machine == "vm" and not dry_run))


if __name__ == "__main__":
    unittest.main()

"""Verify maintenance service tools handle --help and bad flags safely."""

from __future__ import annotations

import contextlib
import importlib
import io
import unittest
from unittest.mock import patch

from common.service_tools import auto_restart_if_needed


_TOOLS = (
    ("common.service_tools.cleanup_maintenance", "cleanup_package_tasks"),
    ("common.service_tools.auto_restart_if_needed", "maintenance_lock"),
    ("common.service_tools.auto_update_apt", "maintenance_lock"),
    ("common.service_tools.auto_update_blender", "active_blender_release"),
    ("common.service_tools.auto_update_github_runner", "maintenance_lock"),
    ("common.service_tools.auto_update_godot", "load_notification_configs_from_state"),
    ("common.service_tools.auto_update_gogs", "_run_update"),
    ("common.service_tools.auto_update_homebox", "_run_update"),
    ("common.service_tools.auto_update_uv", "run_uv_command"),
    ("common.service_tools.headscale_certificates", "enrolled_names"),
    ("common.service_tools.machine_certificate", "collect"),
    ("common.service_tools.web_certificate_renewal", "renew"),
)


class ServiceToolCliHelpTests(unittest.TestCase):
    def test_help_and_unknown_flags_exit_without_running_side_effects(self):
        for module_name, guard_attr in _TOOLS:
            module = importlib.import_module(module_name)
            with self.subTest(module=module_name, flag="--help"):
                stdout = io.StringIO()
                with patch.object(module, guard_attr) as guard, \
                        contextlib.redirect_stdout(stdout):
                    with self.assertRaises(SystemExit) as raised:
                        module.main(["--help"])
                self.assertEqual(raised.exception.code, 0)
                self.assertIn("usage:", stdout.getvalue().lower())
                guard.assert_not_called()

            with self.subTest(module=module_name, flag="--unknown-flag"):
                stderr = io.StringIO()
                with patch.object(module, guard_attr) as guard, \
                        contextlib.redirect_stderr(stderr):
                    with self.assertRaises(SystemExit) as raised:
                        module.main(["--unknown-flag"])
                self.assertEqual(raised.exception.code, 2)
                guard.assert_not_called()

    def test_auto_restart_cancel_flag_dispatches_without_running_restart_check(self):
        with patch.object(auto_restart_if_needed, "cancel_scheduled_restart", return_value=0) as cancel, \
                patch.object(auto_restart_if_needed, "_check_restart") as check_restart:
            self.assertEqual(auto_restart_if_needed.main(["--cancel"]), 0)
        cancel.assert_called_once_with()
        check_restart.assert_not_called()

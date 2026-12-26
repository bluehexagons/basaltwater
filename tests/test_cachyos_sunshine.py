"""Sunshine startup and encoder defaults without live service or GPU changes."""

from __future__ import annotations

from contextlib import ExitStack
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import basaltwater
from common import cachyos_sunshine as sunshine
from lib.cachyos import cachyos_config_from_args
from lib.system_types import get_steps_for_system_type


default_intel_encoder = sunshine._default_intel_encoder


class SunshineSetupTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.parser, _, _ = basaltwater.create_basaltwater_parser()

    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.home = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.config = cachyos_config_from_args(self.parser.parse_args([
            "setup", "agent_cachyos", "localhost", "human", "--sunshine",
        ]))
        self.path = self.home / ".config/sunshine/sunshine.conf"
        self.state = "inactive"
        self.manager_env = {}
        stack.enter_context(patch.object(sunshine, "_home", return_value=self.home))
        stack.enter_context(patch.object(sunshine, "can_manage_system_services", return_value=True))
        stack.enter_context(patch.object(sunshine, "is_dry_run", return_value=False))
        stack.enter_context(patch.object(sunshine.time, "sleep"))
        self.encoder = stack.enter_context(patch.object(sunshine, "_default_intel_encoder"))
        self.probe = stack.enter_context(patch("lib.cachyos_doctor._probe", return_value=("error", "")))
        self.command = stack.enter_context(patch.object(sunshine, "run", side_effect=self.system_command))

    def system_command(self, command, **kwargs):
        text = ""
        if "--property=MainPID" in command:
            text = "ActiveState=active\nMainPID=123\nInvocationID=" + "a" * 32 + "\nResult=success\n"
        elif "show" in command:
            text = (f"LoadState=loaded\nFragmentPath={sunshine.UNIT}\nDropInPaths=\n"
                    f"Restart=on-failure\nActiveState={self.state}\n")
        elif command[0] == "pacman":
            text = "sunshine\n"
        elif command[0] == "busctl":
            text = json.dumps({"type": "as", "data": [f"{key}={value}" for key, value in self.manager_env.items()]})
        elif "is-active" in command:
            text = "active\n"
        elif "is-enabled" in command:
            text = "enabled\n"
        return subprocess.CompletedProcess(command, 0, text, "")

    def test_selection_orders_firewall_before_startup_and_startup_before_readiness(self):
        from common.cachyos_firewall import configure_firewall
        from common.cachyos_steps import report_cachyos_readiness

        self.config.access_sources = ["192.168.1.0/24"]
        functions = [function for _, function in get_steps_for_system_type(self.config)]
        self.assertLess(functions.index(configure_firewall), functions.index(sunshine.configure))
        self.assertLess(functions.index(sunshine.configure), functions.index(report_cachyos_readiness))
        self.config.install_sunshine = False
        self.assertNotIn(sunshine.configure, [function for _, function in get_steps_for_system_type(self.config)])

    def test_setup_enables_package_service_without_root_or_restarting_active_service(self):
        self.state = "active"
        sunshine.configure(self.config)
        calls = [call.args[0] for call in self.command.call_args_list]
        self.assertIn(["systemctl", "--user", "enable", "--now", sunshine.SERVICE], calls)
        self.assertEqual(sum("--property=MainPID" in call for call in calls), 3)
        self.assertFalse(any("sudo" in call or "restart" in call or "stop" in call for call in calls))
        self.encoder.assert_not_called()
        self.probe.assert_not_called()

    def test_crash_after_activation_fails_setup_instead_of_claiming_readiness(self):
        count = 0

        def command(argv, **kwargs):
            nonlocal count
            if "--property=MainPID" in argv:
                count += 1
                result = self.system_command(argv, **kwargs)
                if count > 1:
                    result.stdout = result.stdout.replace("active", "failed").replace("success", "core-dump")
                return result
            return self.system_command(argv, **kwargs)

        self.command.side_effect = command
        with self.assertRaisesRegex(RuntimeError, "did not start"):
            sunshine.configure(self.config)

    def test_restarting_process_cannot_pass_consecutive_active_checks(self):
        for field in ("MainPID", "InvocationID"):
            with self.subTest(field=field):
                count = 0

                def command(argv, **kwargs):
                    nonlocal count
                    result = self.system_command(argv, **kwargs)
                    if "--property=MainPID" in argv:
                        count += 1
                        if field == "MainPID":
                            result.stdout = result.stdout.replace("MainPID=123", f"MainPID={count}")
                        else:
                            result.stdout = result.stdout.replace("a" * 32, f"{count:032x}")
                    return result

                self.command.side_effect = command
                with self.assertRaisesRegex(RuntimeError, "remain stable"):
                    sunshine.configure(self.config)
                self.assertEqual(count, 12)

    def test_slow_start_can_stabilize_after_activation(self):
        count = 0

        def command(argv, **kwargs):
            nonlocal count
            result = self.system_command(argv, **kwargs)
            if "--property=MainPID" in argv:
                count += 1
                if count < 4:
                    result.stdout = result.stdout.replace("ActiveState=active", "ActiveState=activating")
            return result

        self.command.side_effect = command
        sunshine.configure(self.config)
        self.assertEqual(count, 6)

    def test_uninspectable_or_invalid_process_cannot_establish_startup(self):
        for invalid in ("MainPID=0", "InvocationID=" + "0" * 32, "Result=core-dump",
                        "MainPID=123\nMainPID=123"):
            with self.subTest(invalid=invalid):
                def command(argv, **kwargs):
                    result = self.system_command(argv, **kwargs)
                    if "--property=MainPID" in argv:
                        field = invalid.split("=", 1)[0]
                        result.stdout = "\n".join(
                            invalid if line.startswith(field + "=") else line
                            for line in result.stdout.splitlines()) + "\n"
                    return result

                self.command.side_effect = command
                with self.assertRaisesRegex(RuntimeError, "did not start"):
                    sunshine.configure(self.config)

    def test_activation_failure_reports_current_attempt_package_fault_without_raw_logs(self):
        self.probe.return_value = ("ok", (
            "libva info: Trying to open /home/runner/work/build-deps/build-deps/build/libva/lib/dri/iHD_drv_video.so\n"
            "Error: Couldn't initialize va display: unknown libva error\nprivate journal data\n"))

        def command(argv, **kwargs):
            if "enable" in argv:
                self.assertFalse(kwargs["check"])
                return subprocess.CompletedProcess(argv, 1, "", "private systemctl error")
            return self.system_command(argv, **kwargs)

        self.command.side_effect = command
        with patch.object(sunshine.time, "time", return_value=1234567890), \
                self.assertRaisesRegex(RuntimeError, "build-time driver directory") as error:
            sunshine.configure(self.config)
        self.assertIn("Replace or rebuild the native sunshine package", str(error.exception))
        self.assertIn("journalctl --user -u " + sunshine.SERVICE, str(error.exception))
        self.assertNotIn("private", str(error.exception))
        self.assertNotIn("/home/runner", str(error.exception))
        journal = self.probe.call_args.args[0]
        self.assertIn("--since=@1234567890", journal)
        self.assertIn("--unit=" + sunshine.SERVICE, journal)
        self.assertIn("--boot", journal)

    def test_unavailable_journal_or_unrelated_vaapi_errors_keep_generic_guidance(self):
        for status, output in (("error", "private"), ("output-limit", "private"),
                               ("ok", "libva info: Trying to open /usr/lib/dri/iHD_drv_video.so\n"
                                "Error: Couldn't initialize va display: permission denied\n"),
                               ("ok", "libva info: Trying to open /build-deps/build/libva/lib/dri/iHD_drv_video.so\n")):
            with self.subTest(status=status, output=output):
                self.probe.return_value = status, output
                error = str(sunshine._startup_error(1234567890))
                self.assertIn("encoder/capture settings", error)
                self.assertNotIn("Replace or rebuild", error)
                self.assertNotIn("private", error)

    def test_activation_timeout_keeps_actionable_journal_guidance(self):
        def command(argv, **kwargs):
            if "enable" in argv:
                raise TimeoutError("private command data")
            return self.system_command(argv, **kwargs)

        self.command.side_effect = command
        with self.assertRaisesRegex(RuntimeError, "journalctl --user -u " + sunshine.SERVICE) as error:
            sunshine.configure(self.config)
        self.assertNotIn("private", str(error.exception))

    def test_custom_units_and_missing_graphical_session_stop_before_enable(self):
        def command(argv, **kwargs):
            result = self.system_command(argv, **kwargs)
            if "show" in argv:
                result.stdout = result.stdout.replace(sunshine.UNIT, "/home/human/custom.service")
            return result

        self.command.side_effect = command
        with self.assertRaisesRegex(RuntimeError, "custom Sunshine units"):
            sunshine.configure(self.config)
        self.assertFalse(any("enable" in call.args[0] for call in self.command.call_args_list))
        self.command.return_value = subprocess.CompletedProcess([], 3, "inactive\n", "")
        self.command.side_effect = None
        with self.assertRaisesRegex(ValueError, "graphical session"):
            sunshine.preflight(self.config)

    def test_vendor_systemd_and_sunshine_dropins_are_accepted(self):
        for dropin, package in (
            ("/usr/lib/systemd/user/app-.service.d/10-defaults.conf", "systemd"),
            (f"/usr/lib/systemd/user/{sunshine.SERVICE}.d/10-defaults.conf", "sunshine"),
        ):
            with self.subTest(dropin=dropin, package=package):
                self.command.reset_mock()

                def command(argv, **kwargs):
                    if argv == ["pacman", "-Qqo", "--", dropin]:
                        return subprocess.CompletedProcess(argv, 0, f"{package}\n", "")
                    result = self.system_command(argv, **kwargs)
                    if "show" in argv and "--property=DropInPaths" in argv:
                        result.stdout = result.stdout.replace("DropInPaths=\n", f"DropInPaths={dropin}\n")
                    return result

                self.command.side_effect = command
                sunshine.configure(self.config)
                calls = [call.args[0] for call in self.command.call_args_list]
                self.assertIn(["pacman", "-Qqo", "--", dropin], calls)
                self.assertIn(["systemctl", "--user", "enable", "--now", sunshine.SERVICE], calls)

    def test_user_unowned_or_foreign_dropins_stop_before_enable(self):
        cases = (
            (f"/home/human/.config/systemd/user/{sunshine.SERVICE}.d/override.conf", None),
            ("/etc/systemd/user/app-.service.d/override.conf", None),
            (
                "/usr/lib/systemd/user/app-.service.d/10-defaults.conf "
                "/etc/systemd/user/app-.service.d/override.conf",
                "systemd",
            ),
            ("/usr/lib/systemd/user/app-.service.d/99-local.conf", False),
            ("/usr/lib/systemd/user/app-.service.d/99-foreign.conf", "other-pkg"),
        )
        for dropins, owner in cases:
            with self.subTest(dropins=dropins, owner=owner):
                self.command.reset_mock()

                def command(argv, **kwargs):
                    if argv[:3] == ["pacman", "-Qqo", "--"] and argv[3] != sunshine.UNIT and argv[3] != "/usr/bin/sunshine":
                        if owner is False:
                            return subprocess.CompletedProcess(argv, 1, "", "error: No package owns file\n")
                        return subprocess.CompletedProcess(argv, 0, f"{owner}\n", "")
                    result = self.system_command(argv, **kwargs)
                    if "show" in argv and "--property=DropInPaths" in argv:
                        result.stdout = result.stdout.replace("DropInPaths=\n", f"DropInPaths={dropins}\n")
                    return result

                self.command.side_effect = command
                with self.assertRaisesRegex(RuntimeError, "custom Sunshine units"):
                    sunshine.configure(self.config)
                self.assertFalse(any("enable" in call.args[0] for call in self.command.call_args_list))

    def test_dry_run_does_not_create_config_or_touch_services(self):
        self.config.dry_run = True
        sunshine.configure(self.config)
        self.command.assert_not_called()
        self.encoder.assert_not_called()
        self.assertFalse(self.path.parent.exists())

    def test_encoder_uses_the_user_managers_configuration_root(self):
        xdg_root = self.home / "desktop config"
        config_directory = self.home / "systemd config"
        self.manager_env["XDG_CONFIG_HOME"] = xdg_root
        with patch.dict(sunshine.os.environ, {"XDG_CONFIG_HOME": str(self.home / "terminal config")}):
            sunshine.configure(self.config)
            self.encoder.assert_called_once_with(xdg_root / "sunshine/sunshine.conf")
            self.encoder.reset_mock()
            self.manager_env["CONFIGURATION_DIRECTORY"] = config_directory
            sunshine.configure(self.config)
            self.encoder.assert_called_once_with(config_directory / "sunshine/sunshine.conf")

    def test_sunshine_can_migrate_an_existing_config_on_startup(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text("encoder = vulkan\n")
        root = self.home / "new config"
        self.manager_env.update(XDG_CONFIG_HOME=root, SUNSHINE_MIGRATE_CONFIG="1")
        sunshine.configure(self.config)
        self.encoder.assert_not_called()
        self.assertFalse(root.exists())
        self.assertEqual(self.path.read_text(), "encoder = vulkan\n")
        self.command.assert_any_call(["systemctl", "--user", "enable", "--now", sunshine.SERVICE],
                                     check=False, capture_output=True, timeout=30)

    def test_invalid_manager_config_root_stops_before_changes(self):
        self.manager_env["XDG_CONFIG_HOME"] = "relative/config"
        with self.assertRaisesRegex(ValueError, "configuration root must be an absolute path"):
            sunshine.configure(self.config)
        self.encoder.assert_not_called()
        self.assertFalse(any("enable" in call.args[0] for call in self.command.call_args_list))

    def test_verified_intel_defaults_to_vaapi_and_preserves_other_settings(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text("# personal comment\nfps = 60\n")
        vendor = self.home / "vendor"
        vendor.write_text("0x8086\n")
        with patch.object(Path, "glob", return_value=[vendor]), \
                patch("lib.cachyos_health.collect_sunshine_health", return_value=[
                    ("graphics.sunshine-vaapi", "available", "Verified fixture.")]), \
                patch("lib.cachyos_doctor._probe") as probe:
            default_intel_encoder(self.path)
            probe.assert_not_called()
        self.assertIn("fps = 60\n", self.path.read_text())
        self.assertIn("encoder = vaapi\n", self.path.read_text())

    def test_explicit_encoder_or_unverified_hardware_is_preserved(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text("encoder = vulkan\n")
        with patch.object(Path, "glob") as hardware:
            default_intel_encoder(self.path)
            hardware.assert_not_called()
        self.assertEqual(self.path.read_text(), "encoder = vulkan\n")
        self.path.unlink()
        vendor = self.home / "vendor"
        vendor.write_text("0x8086\n")
        with patch.object(Path, "glob", return_value=[vendor]), \
                patch("lib.cachyos_health.collect_sunshine_health", return_value=[
                    ("graphics.sunshine-vaapi", "deferred", "Unknown fixture.")]):
            default_intel_encoder(self.path)
        self.assertFalse(self.path.exists())

    def test_symlinked_config_is_preserved_and_refused(self):
        self.path.parent.mkdir(parents=True)
        outside = self.home / "personal.conf"
        outside.write_text("keep\n")
        self.path.symlink_to(outside)
        with self.assertRaises(ValueError):
            sunshine.configure(self.config)
        self.assertEqual(outside.read_text(), "keep\n")
        self.encoder.assert_not_called()
        self.assertFalse(any("enable" in call.args[0] for call in self.command.call_args_list))


if __name__ == "__main__":
    unittest.main()

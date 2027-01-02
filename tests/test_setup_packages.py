"""Tests for batched initial-setup Debian package pre-installation."""

from __future__ import annotations

import os
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from basaltwater import create_basaltwater_parser
from lib.config import SetupConfig
from lib.remote_utils import CommandTimeoutError, ProbeError
from lib.setup_packages import _planned_step_packages, preinstall_planned_packages
from lib.system_types import get_steps_for_system_type


def setUpModule():
    distro = patch("lib.cachyos.is_cachyos", return_value=False)
    distro.start()
    unittest.addModuleCleanup(distro.stop)


def _parsed_config(*argv: str) -> SetupConfig:
    parser, _, _ = create_basaltwater_parser()
    args = parser.parse_args(["setup", *argv])
    return SetupConfig.from_args(args, args.system_type)


class TestSetupPackages(unittest.TestCase):
    def test_server_dev_plan_collects_safe_utility_and_runtime_packages_only(self):
        config = _parsed_config("server_dev", "localhost", "dev", "--node", "--python")
        steps = get_steps_for_system_type(config)
        with patch("lib.setup_packages.file_contains", return_value=False):
            standard, no_recommends = _planned_step_packages(config, steps)

        standard_names = {pkg for _step, pkgs in standard for pkg in pkgs}
        self.assertTrue({"sudo", "locales", "git", "curl", "python3-venv", "libstdc++6", "libatomic1"} <= standard_names)
        # Daemons/services and steps with reload/migration semantics stay out of upfront batching.
        for excluded in ("ufw", "apparmor", "auditd", "fail2ban", "chrony", "nginx", "xrdp", "xfce4"):
            self.assertNotIn(excluded, standard_names)
        self.assertEqual(no_recommends, [])

    def test_agent_code_vm_collects_both_standard_and_no_recommends_batches(self):
        config = _parsed_config(
            "agent_code_vm",
            "localhost",
            "agent",
            "--node",
            "--python",
            "--claude",
            "--harden-agent",
            "--web-panel",
            "9443",
        )
        steps = get_steps_for_system_type(config)
        with (
            patch("lib.setup_packages.file_contains", return_value=False),
            patch("lib.setup_packages.is_container", return_value=False),
            patch("lib.setup_packages.is_package_installed", return_value=False),
        ):
            standard, no_recommends = _planned_step_packages(config, steps)

        standard_names = {pkg for _step, pkgs in standard for pkg in pkgs}
        no_rec_names = {pkg for _step, pkgs in no_recommends for pkg in pkgs}
        self.assertTrue({
            "sudo", "locales", "dbus-user-session", "build-essential",
            "firefox-esr", "python3-apt", "openssl", "libnss3-tools",
        } <= standard_names)
        self.assertNotIn("qrencode", standard_names)
        self.assertTrue({"wmctrl", "xdg-utils", "at-spi2-core", "webext-ublock-origin-firefox", "bubblewrap", "socat"} <= no_rec_names)
        self.assertNotIn("gh", standard_names)
        self.assertNotIn("xrdp", standard_names)
        self.assertNotIn("xfce4", no_rec_names)

        ssl_config = _parsed_config(
            "agent_code_vm",
            "localhost",
            "agent",
            "--claude",
            "--web-panel",
            "9443",
            "--ssl",
        )
        with (
            patch("lib.setup_packages.file_contains", return_value=False),
            patch("lib.setup_packages.is_container", return_value=False),
            patch("lib.setup_packages.is_package_installed", return_value=False),
        ):
            ssl_standard, _ = _planned_step_packages(ssl_config, get_steps_for_system_type(ssl_config))
        ssl_names = {pkg for _step, pkgs in ssl_standard for pkg in pkgs}
        self.assertTrue({"qrencode", "openssl", "libnss3-tools"} <= ssl_names)

    def test_proxmox_web_panel_includes_openssl_without_chromium_nss_tools(self):
        config = SetupConfig(
            host="localhost",
            username="root",
            system_type="server_proxmox",
            web_panel_port=9443,
            enable_ssl=True,
        )
        steps = get_steps_for_system_type(config)
        with patch("lib.setup_packages.file_contains", return_value=False):
            standard, _no_recommends = _planned_step_packages(config, steps)
        standard_names = {pkg for _step, pkgs in standard for pkg in pkgs}
        self.assertIn("openssl", standard_names)
        self.assertNotIn("libnss3-tools", standard_names)

    def test_flatpak_office_and_firefox_are_not_preinstalled_via_apt(self):
        config = _parsed_config(
            "workstation_dev",
            "localhost",
            "dev",
            "--flatpak",
            "--office",
            "--browser",
            "firefox",
            "--browser",
            "chromium",
        )
        steps = get_steps_for_system_type(config)
        with (
            patch("lib.setup_packages.file_contains", return_value=False),
            patch("lib.setup_packages.is_container", return_value=False),
            patch("lib.setup_packages.is_package_installed", return_value=False),
        ):
            standard, no_recommends = _planned_step_packages(config, steps)

        standard_names = {pkg for _step, pkgs in standard for pkg in pkgs}
        no_rec_names = {pkg for _step, pkgs in no_recommends for pkg in pkgs}
        self.assertNotIn("libreoffice", standard_names)
        self.assertNotIn("firefox-esr", standard_names)
        self.assertNotIn("webext-ublock-origin-firefox", no_rec_names)
        self.assertIn("chromium", standard_names)

    def test_preinstall_skips_when_fewer_than_two_steps_have_missing_packages(self):
        config = _parsed_config("server_dev", "localhost", "dev", "--python")
        steps = get_steps_for_system_type(config)
        with (
            patch("lib.setup_packages.file_contains", return_value=True),
            patch("lib.setup_packages.missing_packages", return_value=["sudo"]),
            patch("lib.setup_packages.run") as mock_run,
        ):
            preinstall_planned_packages(config, steps)

        mock_run.assert_not_called()

    def test_preinstall_batches_across_multiple_steps_in_one_apt_call(self):
        config = _parsed_config("server_dev", "localhost", "dev", "--node", "--python")
        steps = get_steps_for_system_type(config)
        with (
            patch("lib.setup_packages.file_contains", return_value=False),
            patch("lib.setup_packages.missing_packages", return_value=["sudo", "locales", "jq", "python3-venv", "libatomic1"]),
            patch("lib.setup_packages.run", return_value=SimpleNamespace(returncode=0)) as mock_run,
        ):
            preinstall_planned_packages(config, steps)

        mock_run.assert_called_once()
        cmd = mock_run.call_args.args[0]
        self.assertEqual(cmd[:5], ["apt-get", "-o", "DPkg::Lock::Timeout=300", "install", "-y"])
        self.assertIn("sudo", cmd)
        self.assertIn("python3-venv", cmd)
        self.assertIn("libatomic1", cmd)
        self.assertIn("--no-remove", cmd)
        self.assertEqual(mock_run.call_args.kwargs["check"], False)
        self.assertEqual(mock_run.call_args.kwargs["env"]["DEBIAN_FRONTEND"], "noninteractive")

    def test_preinstall_failure_is_non_fatal_so_owning_steps_handle_errors(self):
        config = _parsed_config("server_dev", "localhost", "dev", "--python")
        steps = get_steps_for_system_type(config)
        with (
            patch("lib.setup_packages.file_contains", return_value=False),
            patch("lib.setup_packages.missing_packages", return_value=["sudo", "locales"]),
            patch("lib.setup_packages.run", return_value=SimpleNamespace(returncode=100)) as mock_run,
        ):
            preinstall_planned_packages(config, steps)

        mock_run.assert_called_once()

    def test_preinstall_timeout_and_probe_error_leave_packages_to_owning_steps(self):
        config = _parsed_config("server_dev", "localhost", "dev", "--python")
        steps = get_steps_for_system_type(config)
        with patch("lib.setup_packages.file_contains", return_value=False):
            with (
                patch("lib.setup_packages.missing_packages", return_value=["sudo", "locales"]),
                patch("lib.setup_packages.run", side_effect=CommandTimeoutError("apt-get", 30)) as run,
            ):
                preinstall_planned_packages(config, steps)
                run.assert_called_once()
            with (
                patch("lib.setup_packages.missing_packages", side_effect=ProbeError("unavailable")),
                patch("lib.setup_packages.run") as run,
            ):
                preinstall_planned_packages(config, steps)
                run.assert_not_called()

    def test_packages_that_can_start_network_services_stay_in_owning_steps(self):
        from common.common_steps import install_mail_utils
        from desktop.desktop_environment_steps import install_smbclient

        config = SetupConfig("localhost", "dev", "workstation_dev", include_desktop=True,
                             notify_specs=[["mailbox", "user@example.test"]])
        standard, _ = _planned_step_packages(config, [("Mail", install_mail_utils), ("SMB", install_smbclient)])
        self.assertEqual([packages for _, packages in standard], [("cifs-utils", "smbclient")])

    def test_preinstall_skips_dry_run_and_custom_steps(self):
        for kwargs in (
            dict(dry_run=True),
            dict(custom_steps="ensure_sudo_installed install_cli_tools"),
        ):
            with self.subTest(kwargs=kwargs):
                config = SetupConfig(host="localhost", username="dev", system_type="server_dev", **kwargs)
                with patch("lib.setup_packages.missing_packages") as mock_missing, patch("lib.setup_packages.run") as mock_run:
                    preinstall_planned_packages(config, [])
                mock_missing.assert_not_called()
                mock_run.assert_not_called()

    def test_remote_setup_invokes_preinstall_after_update_and_upgrade_packages(self):
        import remote_setup
        from common.common_steps import update_and_upgrade_packages

        args = SimpleNamespace(deploy_latest=False, dry_run=False, custom_steps=None, system_type="server_dev")
        config = SetupConfig(host="localhost", username="root", system_type="server_dev")
        order: list[str] = []

        def fake_after(_cfg):
            order.append("after")

        fake_update = MagicMock(side_effect=lambda _cfg: order.append("update"))
        fake_update.__module__ = update_and_upgrade_packages.__module__
        fake_update.__name__ = update_and_upgrade_packages.__name__

        with (
            patch.object(remote_setup, "detect_os", return_value="Debian"),
            patch.object(remote_setup, "print_setup_summary"),
            patch.object(remote_setup, "save_machine_state"),
            patch.object(remote_setup, "save_setup_config"),
            patch.object(remote_setup, "_begin_setup_operation"),
            patch.object(remote_setup, "_transition_setup_operation"),
            patch.object(remote_setup, "_complete_setup_operation"),
            patch.object(
                remote_setup,
                "get_steps_for_system_type",
                return_value=[("Update", fake_update), ("After", fake_after)],
            ),
            patch(
                "lib.setup_packages.preinstall_planned_packages",
                side_effect=lambda _cfg, remaining: order.append(f"preinstall:{len(remaining)}"),
            ) as mock_preinstall,
        ):
            self.assertEqual(remote_setup._run_configured_setup_locked(config, args), 0)

        self.assertEqual(order[0], "update")
        self.assertTrue(order[1].startswith("preinstall:"))
        self.assertEqual(order[2], "after")
        mock_preinstall.assert_called_once()


if __name__ == "__main__":
    unittest.main()

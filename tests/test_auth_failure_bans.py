"""Tests for managed Nginx authentication failure bans."""

from __future__ import annotations

import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from lib.auth_failure_bans import (
    configure_nginx_auth_failure_ban,
    reconcile_fail2ban_jails,
    remove_nginx_auth_failure_ban,
)


class AuthFailureBanTest(unittest.TestCase):
    def test_writes_bounded_jail_and_restarts_fail2ban(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            filter_path = os.path.join(temporary, "filter.conf")
            jail_dir = os.path.join(temporary, "jails")
            completed = SimpleNamespace(returncode=0, stdout="`- Jail list:\tbasaltwater-device-pairing\n")
            with (
                patch(
                    "lib.auth_failure_bans.FAIL2BAN_FILTER_PATH",
                    filter_path,
                ),
                patch("lib.auth_failure_bans.FAIL2BAN_JAIL_DIR", jail_dir),
                patch("lib.auth_failure_bans.install_package", return_value=True),
                patch(
                    "lib.auth_failure_bans.run",
                    return_value=completed,
                ) as runner,
            ):
                configure_nginx_auth_failure_ban(
                    "device-pairing",
                    "/var/log/nginx/pairing-auth-failures.log",
                )

            with open(filter_path, encoding="utf-8") as file_obj:
                filter_content = file_obj.read()
            with open(
                os.path.join(jail_dir, "basaltwater-device-pairing.local"),
                encoding="utf-8",
            ) as file_obj:
                jail_content = file_obj.read()
            self.assertIn("<HOST>", filter_content)
            self.assertIn("datepattern = {NONE}", filter_content)
            self.assertIn("maxretry = 5", jail_content)
            self.assertIn("findtime = 10m", jail_content)
            self.assertIn("bantime = 1h", jail_content)
            self.assertIn(
                "logpath = /var/log/nginx/pairing-auth-failures.log",
                jail_content,
            )
            self.assertEqual(
                [call.args[0] for call in runner.call_args_list],
                [
                    "fail2ban-client -t",
                    "systemctl is-enabled fail2ban",
                    "systemctl enable fail2ban",
                    "systemctl restart fail2ban",
                    "fail2ban-client status",
                ],
            )

    def test_unchanged_config_repairs_missing_jail_but_keeps_live_jail(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            filter_path = os.path.join(temporary, "filter.conf")
            jail_dir = os.path.join(temporary, "jails")

            listed = ""

            def run_command(command: str, **_kwargs: object) -> SimpleNamespace:
                nonlocal listed
                if command == "systemctl is-enabled fail2ban":
                    return SimpleNamespace(returncode=0, stdout="enabled\n", stderr="")
                if command == "systemctl is-active fail2ban":
                    return SimpleNamespace(returncode=0, stdout="active\n", stderr="")
                if command == "fail2ban-client status":
                    return SimpleNamespace(returncode=0, stdout=f"`- Jail list:\t{listed}\n")
                if command == "systemctl restart fail2ban":
                    listed = "basaltwater-web-panel, sshd"
                return SimpleNamespace(returncode=0, stdout="", stderr="")

            with (
                patch("lib.auth_failure_bans.FAIL2BAN_FILTER_PATH", filter_path),
                patch("lib.auth_failure_bans.FAIL2BAN_JAIL_DIR", jail_dir),
                patch("lib.auth_failure_bans.install_package", return_value=True),
                patch("lib.auth_failure_bans.run", side_effect=run_command) as runner,
            ):
                configure_nginx_auth_failure_ban(
                    "web-panel", "/var/log/nginx/panel.log", port=9443,
                )
                first_commands = [call.args[0] for call in runner.call_args_list]
                self.assertIn("systemctl restart fail2ban", first_commands)
                self.assertNotIn("systemctl enable fail2ban", first_commands)

                runner.reset_mock()
                configure_nginx_auth_failure_ban(
                    "web-panel", "/var/log/nginx/panel.log", port=9443,
                )
                rerun_commands = [call.args[0] for call in runner.call_args_list]
                self.assertEqual(
                    rerun_commands,
                    ["systemctl is-active fail2ban", "fail2ban-client status", "systemctl is-enabled fail2ban"],
                )

                listed = "basaltwater-web-panel-extra, sshd"
                runner.reset_mock()
                configure_nginx_auth_failure_ban(
                    "web-panel", "/var/log/nginx/panel.log", port=9443,
                )
                runner.assert_any_call("systemctl restart fail2ban")
                self.assertEqual(listed, "basaltwater-web-panel, sshd")

    def test_restart_waits_for_jail_and_reports_persistent_failure(self) -> None:
        for loads in (True, False):
            with self.subTest(loads=loads):
                replies = iter((
                    SimpleNamespace(returncode=1, stdout=""),
                    SimpleNamespace(returncode=0, stdout="`- Jail list:\tsshd\n"),
                ))

                def run_command(command: str, **_kwargs: object) -> SimpleNamespace:
                    if command == "fail2ban-client status":
                        return next(replies)
                    return SimpleNamespace(returncode=0, stdout="enabled\n")

                with (
                    patch("lib.auth_failure_bans.run", side_effect=run_command) as runner,
                    patch("lib.auth_failure_bans.time") as clock,
                ):
                    clock.monotonic.side_effect = [0, 0, 0, 1] if loads else [0, 0, 0, 1, 1, 10]
                    if loads:
                        reconcile_fail2ban_jails(("sshd",), config_changed=True)
                    else:
                        with self.assertRaisesRegex(RuntimeError, "Could not verify Fail2ban jails after restart: xrdp"):
                            reconcile_fail2ban_jails(("xrdp",), config_changed=True)
                    self.assertEqual(
                        [call.args[0] for call in runner.call_args_list],
                        [
                            "fail2ban-client -t", "systemctl is-enabled fail2ban",
                            "systemctl restart fail2ban", "fail2ban-client status", "fail2ban-client status",
                        ],
                    )

    def test_rejects_unmanaged_log_directory(self) -> None:
        with self.assertRaisesRegex(ValueError, "/var/log/nginx"):
            configure_nginx_auth_failure_ban("gogs", "/tmp/gogs.log")

    def test_custom_port_protects_the_actual_listener(self) -> None:
        with (
            patch("lib.auth_failure_bans.install_package", return_value=True),
            patch("lib.auth_failure_bans.write_text_atomic") as write,
            patch("lib.auth_failure_bans.reconcile_fail2ban_jails"),
        ):
            configure_nginx_auth_failure_ban("web-panel", "/var/log/nginx/panel.log", port=9443)
        self.assertIn("\nport = 9443\n", write.call_args.args[1])

    def test_invalid_port_is_rejected_before_installation(self) -> None:
        with patch("lib.auth_failure_bans.install_package") as install:
            for port in (0, 65536, True, "9443"):
                with self.subTest(port=port), self.assertRaises(ValueError):
                    configure_nginx_auth_failure_ban("web-panel", "/var/log/nginx/panel.log", port=port)
        install.assert_not_called()

    def test_removes_managed_jail_and_reloads_fail2ban(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            jail_path = os.path.join(temporary, "basaltwater-gogs.local")
            with open(jail_path, "w", encoding="utf-8") as file_obj:
                file_obj.write("stale")
            completed = SimpleNamespace(returncode=0, stdout="", stderr="")
            with (
                patch("lib.auth_failure_bans.FAIL2BAN_JAIL_DIR", temporary),
                patch(
                    "lib.auth_failure_bans.run",
                    return_value=completed,
                ) as runner,
            ):
                remove_nginx_auth_failure_ban("gogs")

            self.assertFalse(os.path.exists(jail_path))
            runner.assert_called_once_with(
                "fail2ban-client reload",
                check=False,
                capture_output=True,
            )


if __name__ == "__main__":
    unittest.main()

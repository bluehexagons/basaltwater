"""Focused tests for Ubuntu WSL setup boundaries and source preparation."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from common import wsl_steps
from lib.config import SetupConfig
from plugins.wsl import build_wsl_steps
from windows import wsl_prepare


class WslStepTests(unittest.TestCase):
    def _config(self, **overrides):
        values = dict(system_type="server_wsl", machine_type="wsl", username="agent",
                      host="localhost", web_interfaces=(), t3code_desktop=False,
                      enable_rdp=False, storage_mounts=(), swap_files=(), swap_devices=(),
                      enable_ssl=False, enable_cloudflare=False,
                      is_build_server=False, enable_webhook_builds=False, enable_github_runner=False)
        values.update(overrides)
        return SimpleNamespace(**values)

    def test_preflight_rejects_nonlocal_and_linux_webhook_configuration(self):
        with patch.object(wsl_steps, "is_dry_run", return_value=True):
            for config in (self._config(host="example.com"),
                           self._config(enable_webhook_builds=True),
                           self._config(enable_github_runner=True),
                           self._config(machine_type="vm")):
                with self.subTest(config=config), self.assertRaises(ValueError):
                    wsl_steps.preflight_wsl(config)

    def test_preflight_requires_ubuntu_systemd_and_wsl(self):
        config = self._config()
        with patch.object(wsl_steps, "is_dry_run", return_value=False), \
             patch.object(wsl_steps.platform, "freedesktop_os_release", return_value={"ID": "ubuntu"}), \
             patch.object(wsl_steps, "detect_machine_type", return_value="wsl"), \
             patch.object(wsl_steps.os, "geteuid", return_value=0), \
             patch.object(wsl_steps.pwd, "getpwnam"), \
             patch.object(wsl_steps.Path, "read_text", return_value="systemd\n"):
            wsl_steps.preflight_wsl(config)
        with patch.object(wsl_steps, "is_dry_run", return_value=False), \
             patch.object(wsl_steps.platform, "freedesktop_os_release", return_value={"ID": "debian"}):
            with self.assertRaisesRegex(ValueError, "requires Ubuntu"):
                wsl_steps.preflight_wsl(config)

    def test_base_package_actions_are_bounded_to_apt(self):
        with patch.object(wsl_steps, "is_dry_run", return_value=False), \
             patch.object(wsl_steps, "run") as run, \
             patch.dict(os.environ, {"DEBIAN_FRONTEND": "dialog"}):
            wsl_steps.install_wsl_base(self._config())
            self.assertEqual(os.environ["DEBIAN_FRONTEND"], "dialog")
        commands = [invocation.args[0] for invocation in run.call_args_list]
        self.assertEqual([command[:2] for command in commands],
                         [["apt-get", verb] for verb in ("update", "upgrade", "install", "autoclean")])
        self.assertIn("APT::Update::Error-Mode=any", commands[0])
        self.assertIn("--with-new-pkgs", commands[1])
        for command in commands[1:3]:
            self.assertIn("--no-remove", command)
            self.assertIn("Dpkg::Options::=--force-confold", command)
        for command in commands[1:]:
            self.assertIn("DPkg::Lock::Timeout=300", command)
        self.assertIn("sudo", commands[2])
        for invocation in run.call_args_list:
            self.assertEqual(invocation.kwargs["env"]["DEBIAN_FRONTEND"], "noninteractive")

    def test_base_package_defers_upstream_apt_error_when_packages_installed(self):
        from lib.package_update_errors import deferred_updates

        config = self._config()
        failed_update = subprocess.CompletedProcess(
            ["apt-get", "update"], 100, "",
            "E: Failed to fetch http://archive.ubuntu.com/ubuntu/dists/noble/InRelease  503  Service Unavailable\n",
        )
        with patch.object(wsl_steps, "is_dry_run", return_value=False), \
             patch.object(wsl_steps, "run", return_value=failed_update) as run, \
             patch.object(wsl_steps, "missing_packages", return_value=[]):
            wsl_steps.install_wsl_base(config)
        run.assert_called_once()
        self.assertEqual(deferred_updates(config)[0].failure.category, "mirror_network")

        with patch.object(wsl_steps, "is_dry_run", return_value=False), \
             patch.object(wsl_steps, "run", return_value=failed_update), \
             patch.object(wsl_steps, "missing_packages", return_value=["ripgrep"]), \
             self.assertRaisesRegex(RuntimeError, "Required WSL packages are missing.*ripgrep"):
            wsl_steps.install_wsl_base(self._config())

    def test_readiness_reports_pending_distro_restart(self):
        for pending in (False, True):
            with self.subTest(pending=pending), patch.object(wsl_steps, "is_dry_run", return_value=False), \
                 patch.object(wsl_steps.shutil, "which", return_value="/usr/bin/tool"), \
                 patch.object(wsl_steps, "Path") as path, patch("builtins.print") as output:
                path.return_value.is_file.return_value = pending
                wsl_steps.report_wsl_readiness(self._config())
                path.assert_called_once_with("/run/reboot-required")
                self.assertEqual(any("requires a distribution restart" in message.args[0]
                                     for message in output.call_args_list), pending)
                self.assertEqual(output.call_args.args[0], "  Ubuntu WSL tools ready for agent")

    def test_agents_receive_helpers_after_tools_and_before_readiness(self):
        for tools in (["codex"], ["claude"], ["opencode"], ["codex", "claude"], ["gh"], []):
            with self.subTest(tools=tools):
                config = SetupConfig(host="localhost", username="agent", system_type="server_wsl",
                                     machine_type="wsl", agent_tools=tools)
                functions = [function.__name__ for _title, function in build_wsl_steps(config)]
                if set(tools).intersection({"codex", "claude", "opencode"}):
                    self.assertEqual(functions[-4:], ["install_agent_cli_launcher", "install_wsl_agent_skills",
                                                     "update_managed_agent_tools", "report_wsl_readiness"])
                    for tool in tools:
                        self.assertLess(functions.index(f"install_{tool}"),
                                        functions.index("update_managed_agent_tools"))
                else:
                    self.assertNotIn("install_agent_cli_launcher", functions)
                    self.assertNotIn("install_wsl_agent_skills", functions)
                    self.assertNotIn("update_managed_agent_tools", functions)

    def test_skill_dry_run_never_writes_catalogs(self):
        with patch.object(wsl_steps, "is_dry_run", return_value=True), \
             patch("common.agent_steps.install_managed_agent_skills") as install:
            wsl_steps.install_wsl_agent_skills(self._config())
        install.assert_not_called()

    def test_antigravity_only_replays_to_the_distro_with_readiness_command(self):
        config = SetupConfig(host="localhost", username="agent", system_type="server_wsl",
                             machine_type="wsl", agent_tools=["antigravity"])
        saved = SetupConfig.from_dict(config.host, config.system_type, config.to_dict())
        self.assertEqual(saved.selected_agent_tools(), ["antigravity"])
        self.assertEqual([function.__name__ for _, function in build_wsl_steps(saved)], [
            "preflight_wsl", "install_wsl_base", "install_antigravity",
            "install_agent_cli_launcher", "install_wsl_agent_skills", "report_wsl_readiness",
        ])


class WslPrepareTests(unittest.TestCase):
    def test_account_hierarchy_and_marker_are_synced_before_useradd(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            accounts = root / "state/accounts"
            synced = set()

            def sync(descriptor):
                metadata = wsl_prepare.os.fstat(descriptor)
                synced.add((metadata.st_dev, metadata.st_ino))

            def run(command, **_kwargs):
                if command[0] == "useradd":
                    for path in (root, accounts.parent, accounts):
                        metadata = path.stat()
                        self.assertIn((metadata.st_dev, metadata.st_ino), synced)
                    self.assertTrue(wsl_prepare.read_json_file(str(accounts / "agent.json"))["password_pending"])

            with patch.object(wsl_prepare, "CONF", root / "wsl.conf"), \
                 patch.object(wsl_prepare, "ACCOUNTS", accounts), \
                 patch.object(wsl_prepare.os, "geteuid", return_value=0), \
                 patch.object(wsl_prepare.os, "fchown"), \
                 patch.object(wsl_prepare.os, "fsync", side_effect=sync), \
                 patch.object(wsl_prepare.platform, "freedesktop_os_release", return_value={"ID": "ubuntu"}), \
                 patch.object(wsl_prepare.pwd, "getpwnam", side_effect=KeyError("agent")), \
                 patch.object(wsl_prepare.subprocess, "run", side_effect=run):
                wsl_prepare.configure("agent")

    def test_directory_sync_failure_stops_before_account_operations(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with patch.object(wsl_prepare, "CONF", root / "wsl.conf"), \
                 patch.object(wsl_prepare, "ACCOUNTS", root / "state/accounts"), \
                 patch.object(wsl_prepare.os, "geteuid", return_value=0), \
                 patch.object(wsl_prepare.os, "fchown"), \
                 patch.object(wsl_prepare.os, "fsync", side_effect=OSError("directory sync failed")), \
                 patch.object(wsl_prepare.platform, "freedesktop_os_release", return_value={"ID": "ubuntu"}), \
                 patch.object(wsl_prepare.pwd, "getpwnam") as lookup, \
                 patch.object(wsl_prepare.subprocess, "run") as run:
                with self.assertRaisesRegex(OSError, "directory sync failed"):
                    wsl_prepare.configure("agent")
                lookup.assert_not_called()
                run.assert_not_called()

    def test_invalid_account_marker_stops_before_account_operations(self):
        for content in ('null', '{"version": 2, "password_pending": true}',
                        '{"version": 1, "password_pending": 1}'):
            with self.subTest(content=content), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                accounts = root / "accounts"
                accounts.mkdir()
                marker = accounts / "agent.json"
                marker.write_text(content)
                with patch.object(wsl_prepare, "CONF", root / "wsl.conf"), \
                     patch.object(wsl_prepare, "ACCOUNTS", accounts), \
                     patch.object(wsl_prepare.os, "geteuid", return_value=0), \
                     patch.object(wsl_prepare.os, "fchown"), \
                     patch.object(wsl_prepare.platform, "freedesktop_os_release", return_value={"ID": "ubuntu"}), \
                     patch.object(wsl_prepare.pwd, "getpwnam") as lookup, \
                     patch.object(wsl_prepare.subprocess, "run") as run:
                    with self.assertRaisesRegex(ValueError, "account preparation state"):
                        wsl_prepare.configure("agent")
                    lookup.assert_not_called()
                    run.assert_not_called()
                self.assertEqual(marker.read_text(), content)

    def test_interrupted_managed_password_is_retried_before_sudo_and_completion(self):
        for interruption in (subprocess.CalledProcessError(1, "passwd"), KeyboardInterrupt()):
            with self.subTest(interruption=type(interruption)), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                calls = []
                exists = False

                def lookup(_username):
                    if not exists:
                        raise KeyError("agent")
                    return SimpleNamespace(pw_name="agent")

                def run(command, **_kwargs):
                    nonlocal exists
                    calls.append(command)
                    if command[0] == "useradd":
                        exists = True
                    if command[0] == "passwd" and len(calls) == 2:
                        raise interruption

                with patch.object(wsl_prepare, "CONF", root / "wsl.conf"), \
                     patch.object(wsl_prepare, "ACCOUNTS", root / "accounts"), \
                     patch.object(wsl_prepare.os, "geteuid", return_value=0), \
                     patch.object(wsl_prepare.os, "fchown"), \
                     patch.object(wsl_prepare.platform, "freedesktop_os_release", return_value={"ID": "ubuntu"}), \
                     patch.object(wsl_prepare.pwd, "getpwnam", side_effect=lookup), \
                     patch.object(wsl_prepare.subprocess, "run", side_effect=run):
                    with self.assertRaises(type(interruption)):
                        wsl_prepare.configure("agent")
                    marker = root / "accounts/agent.json"
                    self.assertTrue(wsl_prepare.read_json_file(str(marker))["password_pending"])
                    self.assertEqual(marker.stat().st_mode & 0o777, 0o600)
                    self.assertEqual(marker.parent.stat().st_mode & 0o777, 0o700)
                    self.assertFalse((root / "wsl.conf").exists())
                    wsl_prepare.configure("agent")
                    self.assertFalse(wsl_prepare.read_json_file(str(marker))["password_pending"])
                    wsl_prepare.configure("agent")
                self.assertEqual([call[0] for call in calls],
                                 ["useradd", "passwd", "passwd", "usermod", "usermod"])

    def test_preexisting_locked_account_does_not_receive_password_prompt(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with patch.object(wsl_prepare, "CONF", root / "wsl.conf"), \
                 patch.object(wsl_prepare, "ACCOUNTS", root / "accounts"), \
                 patch.object(wsl_prepare.os, "geteuid", return_value=0), \
                 patch.object(wsl_prepare.os, "fchown"), \
                 patch.object(wsl_prepare.platform, "freedesktop_os_release", return_value={"ID": "ubuntu"}), \
                 patch.object(wsl_prepare.pwd, "getpwnam"), \
                 patch.object(wsl_prepare.subprocess, "run") as run:
                wsl_prepare.configure("agent")
                wsl_prepare.configure("agent")
            self.assertEqual([call.args[0][0] for call in run.call_args_list], ["usermod", "usermod"])
            self.assertFalse((root / "accounts/agent.json").exists())

    def test_ini_insertion_separates_an_unterminated_existing_setting(self):
        for section, key, value in (("boot", "systemd", "true"), ("user", "default", "agent")):
            with self.subTest(section=section):
                lines = [f"[{section}]\n", "unrelated=preserved"]
                self.assertTrue(wsl_prepare._set_ini_value(lines, section, key, value))
                self.assertEqual("".join(lines), f"[{section}]\nunrelated=preserved\n{key}={value}\n")
                self.assertFalse(wsl_prepare._set_ini_value(lines, section, key, value))

    def test_ini_changes_preserve_unrelated_settings_and_are_idempotent(self):
        lines = ["[interop]\n", "appendWindowsPath=false\n"]
        self.assertTrue(wsl_prepare._set_ini_value(lines, "boot", "systemd", "true"))
        self.assertTrue(wsl_prepare._set_ini_value(lines, "user", "default", "agent"))
        self.assertFalse(wsl_prepare._set_ini_value(lines, "boot", "systemd", "true"))
        self.assertIn("appendWindowsPath=false\n", lines)

    def test_stage_copies_pinned_source_and_reuses_marker(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source"
            (source / "plugins").mkdir(parents=True)
            (source / "plugins/wsl.py").write_text("ready\n", encoding="utf-8")
            revision = "a" * 40
            with patch.object(wsl_prepare, "RELEASES", root / "releases"), \
                 patch.object(wsl_prepare.os, "geteuid", return_value=0):
                wsl_prepare.stage(str(source), revision)
                wsl_prepare.stage(str(source), revision)
            self.assertEqual((root / "releases" / revision / "plugins/wsl.py").read_text(),
                             "ready\n")

    def test_stage_rejects_symlink_and_bad_revision(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source"
            (source / "plugins").mkdir(parents=True)
            (source / "plugins/wsl.py").write_text("ready\n", encoding="utf-8")
            (source / "link").symlink_to("plugins/wsl.py")
            with patch.object(wsl_prepare, "RELEASES", root / "releases"), \
                 patch.object(wsl_prepare.os, "geteuid", return_value=0):
                with self.assertRaisesRegex(ValueError, "commit SHA"):
                    wsl_prepare.stage(str(source), "main")
                with self.assertRaisesRegex(ValueError, "symbolic link"):
                    wsl_prepare.stage(str(source), "b" * 40)


if __name__ == "__main__":
    unittest.main()

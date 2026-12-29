"""CachyOS agent boundaries and user-tool setup; all host commands are mocked."""

from __future__ import annotations

from contextlib import contextmanager, nullcontext
import os
import io
import shlex
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import mock_open, patch

import basaltwater
import remote_setup
from common import cachyos_steps as steps
from lib.cachyos import cachyos_config_from_args, preflight_cachyos
from lib.config import SetupConfig
from lib.remote_utils import CommandTimeoutError
from lib.system_types import get_steps_for_system_type


class CachyOSSetupTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.parser, _, _ = basaltwater.create_basaltwater_parser()

    def config(self, *options):
        return cachyos_config_from_args(self.parser.parse_args(
            ["setup", "agent_cachyos", "localhost", "human", "--agent-tool", "codex", *options]))

    def test_default_plan_upgrades_system_before_installing_workstation_tools(self):
        from common.cachyos_cleanup import recover_cachyos_package_space

        config = self.config()
        self.assertEqual(config.selected_agent_tools(), ["gh", "codex"])
        self.assertFalse(config.auto_restart)
        self.assertFalse(config.include_desktop)
        self.assertIsNone(config.browser_automation)
        self.assertIsNone(config.web_interfaces)
        functions = [function for _, function in get_steps_for_system_type(config)]
        self.assertTrue(all(function.__module__ in {"common.cachyos_steps", "common.cachyos_cleanup"}
                            for function in functions))
        self.assertNotIn(steps.install_cachyos_t3, functions)
        self.assertLess(functions.index(recover_cachyos_package_space),
                        functions.index(steps.upgrade_cachyos_packages))
        self.assertLess(functions.index(steps.upgrade_cachyos_packages),
                        functions.index(steps.install_cachyos_packages))

    def test_rejects_unsupported_options_before_target_execution(self):
        cases = [
            ["--rdp"], ["--harden-agent"], ["--harden-user"], ["--nopasswd"],
            ["--browser-automation", "playwright"], ["--provision-on", "pve"],
            ["--machine", "vm"], ["--node", "--auto-restart"],
            ["--steps", "install_desktop"], ["--apt", "vim"],
            ["--agent-auth", "login"], ["--t3code-ready"],
            ["--web-interface", "t3code", "--web-interface-host", "0.0.0.0"],
        ]
        for options in cases:
            with self.subTest(options=options), patch("remote_setup.run_cachyos_setup") as execute:
                args = self.parser.parse_args(["setup", "agent_cachyos", "localhost", "human", "--agent-tool", "codex", *options])
                self.assertEqual(basaltwater.run_setup_command(args), 1)
                execute.assert_not_called()

    def test_t3_lan_bind_accepts_private_ipv4_and_rejects_public(self):
        config = self.config(
            "--web-interface", "t3code", "--web-interface-host", "192.168.1.50",
        )
        self.assertEqual(config.web_interface_host, "192.168.1.50")
        for host in ("8.8.8.8", "0.0.0.0", "2001:db8::10", "192.0.2.1", "169.254.1.2",
                     "198.51.100.1", "240.0.0.1", "127.0.0.2", "192.168.1.50/24"):
            with self.subTest(host=host):
                with self.assertRaisesRegex(ValueError, "private IPv4"):
                    cachyos_config_from_args(self.parser.parse_args([
                        "setup", "agent_cachyos", "localhost", "human", "--agent-tool", "codex",
                        "--web-interface", "t3code", "--web-interface-host", host,
                    ]))

    def test_t3_localhost_is_normalized_and_server_port_requires_web_mode(self):
        config = self.config("--web-interface", "t3code", "--web-interface-host", "localhost")
        self.assertEqual(config.web_interface_host, "127.0.0.1")
        for options in ([], ["--t3code-desktop"]):
            with self.assertRaisesRegex(ValueError, "port requires"):
                self.config(*options, "--web-interface-port", "4000")

    def test_rejects_remote_target(self):
        args = self.parser.parse_args(["setup", "agent_cachyos", "example.com", "human"])
        with self.assertRaisesRegex(ValueError, "local setup only"):
            cachyos_config_from_args(args)

    def test_desktop_selection_roundtrips_without_headless_dependencies(self):
        config = self.config("--t3code-desktop")
        self.assertTrue(config.t3code_desktop)
        self.assertFalse(config.install_node)
        self.assertIsNone(config.web_interfaces)
        self.assertIn("--t3code-desktop", config.to_remote_args())
        self.assertTrue(SetupConfig.from_dict("localhost", "agent_cachyos", config.to_dict()).t3code_desktop)
        restored = cachyos_config_from_args(self.parser.parse_args(shlex.split(" ".join(config.to_setup_command()))[1:]))
        self.assertTrue(restored.t3code_desktop)
        functions = [function for _, function in get_steps_for_system_type(config)]
        self.assertIn(steps.install_cachyos_t3_desktop, functions)
        self.assertNotIn(steps.install_cachyos_t3, functions)
        self.assertLess(functions.index(steps.install_cachyos_skills), functions.index(steps.install_cachyos_t3_desktop))

    def test_desktop_rejects_web_mode_other_profiles_and_missing_provider(self):
        with patch("sys.stderr", new_callable=io.StringIO), self.assertRaises(SystemExit):
            self.config("--t3code-desktop", "--web-interface", "t3code")
        for extra in ({"web_interfaces": ["t3code"]}, {"t3code_ready": True}):
            with self.assertRaisesRegex(ValueError, "cannot be combined"):
                SetupConfig(host="localhost", username="human", system_type="agent_cachyos", t3code_desktop=True, **extra)
        with self.assertRaisesRegex(ValueError, "requires the agent_cachyos"):
            SetupConfig(host="localhost", username="human", system_type="pc_dev", t3code_desktop=True)
        with self.assertRaisesRegex(ValueError, "provider CLI"):
            self.config("--t3code-desktop", "--no-agent-tool", "codex")

    def test_setup_command_places_t3_options_after_positionals(self):
        for profile, option in (("agent_cachyos", "t3code_desktop"),
                                ("server_dev", "t3code_ready")):
            config = SetupConfig(host="localhost", username="human", system_type=profile,
                                 install_codex=True, **{option: True})
            for include_username in (True, False):
                with self.subTest(profile=profile, include_username=include_username):
                    command = shlex.split(" ".join(config.to_setup_command(include_username)))
                    positionals = ["basaltw", "setup", profile, "localhost"]
                    if include_username:
                        positionals.append("human")
                    self.assertEqual(command[:len(positionals)], positionals)
                    args = self.parser.parse_args(command[1:])
                    self.assertEqual(args.username, "human" if include_username else None)
                    self.assertTrue(getattr(args, option))

    def test_desktop_dry_run_does_not_probe_or_install(self):
        with patch("common.cachyos_t3.run") as run, patch("lib.cachyos.is_cachyos", return_value=False):
            self.assertEqual(remote_setup.run_cachyos_setup(self.config("--t3code-desktop", "--dry-run")), 0)
        run.assert_not_called()

    def test_remote_parser_has_same_defaults(self):
        from lib.arg_parser import create_setup_argument_parser
        parser = create_setup_argument_parser("test", for_remote=True, allow_steps=True)
        config = cachyos_config_from_args(parser.parse_args(
            ["--system-type", "agent_cachyos", "--username", "human", "--agent-tool", "codex"]), for_remote=True)
        self.assertEqual(config, self.config())

    def test_weekly_cleanup_is_updated_only_when_enabled_and_outdated(self):
        command = ["sudo", "/usr/bin/bash", "/example/scripts/cachyos-cleanup/install.sh", "--compact-packages"]
        completed = [subprocess.CompletedProcess(command, code) for code in (0, 1)]
        for enabled, installer, outcome, message in (
            (False, command, None, "not enabled"),
            (True, None, None, "already matches"),
            (True, command, completed[0], "Weekly cleanup updated"),
            (True, command, completed[1], "keeps its previous version"),
            (True, command, steps.CommandTimeoutError("install", 600), "keeps its previous version"),
        ):
            with self.subTest(message=message, outcome=outcome), \
                    patch("lib.cachyos_health.weekly_cleanup_enabled", return_value=enabled), \
                    patch("lib.cachyos_health.weekly_cleanup_installer", return_value=installer), \
                    patch.object(steps, "run", side_effect=[outcome]) as run, \
                    patch("sys.stdout", new_callable=io.StringIO) as output:
                steps.update_weekly_cleanup(self.config())
            self.assertIn(message, output.getvalue())
            if outcome is None:
                run.assert_not_called()
            else:
                self.assertEqual(run.call_args.args[0], command)
                self.assertTrue(run.call_args.kwargs["interactive"])
                self.assertFalse(run.call_args.kwargs["check"])

    def test_dry_run_never_invokes_steps_or_system_probes(self):
        from lib.remote_utils import is_dry_run, set_dry_run
        set_dry_run(False)
        with patch("lib.cachyos.is_cachyos", return_value=False), patch.object(steps, "run") as run, \
                patch("sys.stdout", new_callable=io.StringIO) as output:
            self.assertEqual(remote_setup.run_cachyos_setup(self.config("--dry-run")), 0)
        self.assertFalse(is_dry_run())
        run.assert_not_called()
        self.assertIn("DRY-RUN MODE ENABLED", output.getvalue())
        self.assertIn("  01. Observing workstation health", output.getvalue())
        self.assertNotIn("Step completed in", output.getvalue())

    def test_apply_reports_step_outcomes_for_local_setup(self):
        @contextmanager
        def lock(_config):
            try:
                yield
            finally:
                self.assertIn("Run notes:", output.getvalue())

        def check_packages(_config):
            print("  ⚠ Package check failed; review the configuration")

        for failure in (None, "Installing tools", "Finalizing workstation setup"):
            def fail_stage(stage):
                if failure == stage:
                    raise RuntimeError("Setup interrupted\nRetry setup")

            with self.subTest(failure=failure), \
                    patch("lib.cachyos.preflight_cachyos"), \
                    patch("common.cachyos_t3.setup_completion_lock", side_effect=lock), \
                    patch("common.cachyos_t3.finalize_setup", side_effect=lambda _: fail_stage("Finalizing workstation setup")), \
                    patch("common.cachyos_reboot.report_reboot_notice"), \
                    patch.object(remote_setup.SetupReport, "include_disk_usage"), \
                    patch("sys.stdout", new_callable=io.StringIO) as output:
                with patch.object(remote_setup, "get_steps_for_system_type", return_value=[
                    ("Checking packages", check_packages), ("Installing tools", lambda _: fail_stage("Installing tools")),
                ]):
                    if failure:
                        with self.assertRaisesRegex(RuntimeError, "Setup interrupted"):
                            remote_setup.run_cachyos_setup(self.config())
                    else:
                        self.assertEqual(remote_setup.run_cachyos_setup(self.config()), 0)

                transcript = output.getvalue()
                self.assertIn("50% [1/2] Checking packages", transcript)
                self.assertIn("100% [2/2] Installing tools", transcript)
                self.assertIn("✓ Step completed in", transcript)
                self.assertIn("⚠ [Checking packages] Package check failed; review the configuration", transcript)
                if failure:
                    self.assertIn(f"✗ Step '{failure}' failed: Setup interrupted Retry setup", transcript)
                    self.assertNotRegex(transcript, r"✓ CachyOS\b.*\bcomplete\b")
                else:
                    self.assertRegex(transcript, r"✓ CachyOS\b.*\bcomplete\b")

    def test_apply_rejects_non_cachyos_before_steps(self):
        with patch("lib.cachyos.is_cachyos", return_value=False), \
                patch("common.cachyos_t3.setup_completion_lock", side_effect=lambda config: nullcontext()), \
                patch.object(steps, "run") as run, patch("sys.stdout", new_callable=io.StringIO) as output:
            with self.assertRaisesRegex(ValueError, "requires CachyOS"):
                remote_setup.run_cachyos_setup(self.config())
        run.assert_not_called()
        self.assertIn("✗ Step 'Checking workstation prerequisites' failed:", output.getvalue())

    def test_apply_saves_and_finalizes_after_a_node_version_failure(self):
        config = self.config("--node")

        def run(argv, home, **kwargs):
            if argv == ["/usr/bin/node", "--version"]:
                return subprocess.CompletedProcess(
                    argv, 127, "", "/usr/bin/node: error while loading shared libraries: "
                    "libexample.so.37: cannot open shared object file: No such file or directory\n"
                    "private command output\n",
                )
            return subprocess.CompletedProcess(argv, 0, "version\n", "")

        with patch("lib.cachyos.preflight_cachyos"), \
                patch("common.cachyos_t3.setup_completion_lock", return_value=nullcontext()), \
                patch("common.cachyos_t3.finalize_setup") as finalize, \
                patch("common.cachyos_reboot.report_reboot_notice"), \
                patch("lib.cachyos_refresh.save_successful_setup") as save, \
                patch.object(remote_setup.SetupReport, "include_disk_usage"), \
                patch.object(remote_setup, "get_steps_for_system_type", return_value=[
                    ("Checking local coding tool readiness", steps.report_cachyos_readiness),
                    ("Saving successful local setup", steps.save_cachyos_setup),
                ]), \
                patch.object(steps, "_home", return_value=Path("/home/human")), \
                patch.object(steps.shutil, "which", side_effect=lambda name, **kw: "/usr/bin/" + name), \
                patch.object(steps, "_user_run", side_effect=run), \
                patch("sys.stdout", new_callable=io.StringIO) as output:
            self.assertEqual(remote_setup.run_cachyos_setup(config), 0)

        save.assert_called_once_with(config)
        finalize.assert_called_once_with(config)
        transcript = output.getvalue()
        self.assertIn("⚠ [Checking local coding tool readiness] WARNING: node failed its version check "
                      "(exit status 127, missing shared library libexample.so.37)", transcript)
        self.assertIn("npm: executable verified", transcript)
        self.assertIn("pnpm: executable verified", transcript)
        self.assertIn("✓ CachyOS coding setup complete!", transcript)
        self.assertNotIn("private command output", transcript)
        self.assertNotIn("Errors (", transcript)

    def test_preflight_rejects_different_user_and_virtual_machine(self):
        account = SimpleNamespace(pw_uid=1000, pw_dir="/home/human")
        with patch("lib.cachyos.is_cachyos", return_value=True), \
             patch("lib.cachyos.platform.machine", return_value="x86_64"), \
             patch("lib.cachyos.pwd.getpwnam", return_value=account), \
             patch("lib.cachyos.os.geteuid", return_value=0):
            with self.assertRaisesRegex(ValueError, "without sudo"):
                preflight_cachyos(self.config("--no-ssh"))
        with patch("lib.cachyos.is_cachyos", return_value=True), \
             patch("lib.cachyos.platform.machine", return_value="x86_64"), \
             patch("lib.cachyos.pwd.getpwnam", return_value=account), \
             patch("lib.cachyos.os.geteuid", return_value=1000), \
             patch.dict(os.environ, {"SSH_CONNECTION": "", "SSH_TTY": ""}), \
             patch("lib.machine_state.detect_machine_type", return_value="vm"):
            with self.assertRaisesRegex(ValueError, "bare-metal"):
                preflight_cachyos(self.config("--no-ssh"))

    def test_preflight_allows_ssh_session_with_existing_account_and_home(self):
        with tempfile.TemporaryDirectory() as home, \
                patch("lib.cachyos.is_cachyos", return_value=True), \
                patch("lib.cachyos.platform.machine", return_value="x86_64"), \
                patch("lib.cachyos.pwd.getpwnam", return_value=SimpleNamespace(pw_uid=1000, pw_dir=home)), \
                patch("lib.cachyos.os.geteuid", return_value=1000), \
                patch("lib.cachyos.os.path.expanduser", return_value=home), \
                patch.dict(os.environ, {"SSH_CONNECTION": "192.168.1.2 1234 192.168.1.3 22",
                                        "SSH_TTY": "/dev/pts/1", "CODEX_HOME": ""}), \
                patch("lib.machine_state.detect_machine_type", return_value="hardware"), \
                patch("lib.cachyos.shutil.which", return_value="/usr/bin/mock"), \
                patch("lib.cachyos.open", mock_open(read_data=b"NoNewPrivs:\t0\n"), create=True), \
                patch("common.cachyos_software.preflight_software") as software, \
                patch("common.cachyos_ssh.preflight") as ssh, \
                patch("common.cachyos_firewall.access_sources", return_value=["192.168.1.0/24"]), \
                patch("common.cachyos_firewall.preflight_firewall") as firewall:
            config = self.config()
            preflight_cachyos(config)
            with patch("lib.cachyos.os.path.expanduser", return_value=home + "/other"), \
                    self.assertRaisesRegex(ValueError, "HOME must belong"):
                preflight_cachyos(self.config("--no-ssh"))
            with patch("lib.remote_utils.run", return_value=subprocess.CompletedProcess([], 1)) as bus, \
                    self.assertRaisesRegex(ValueError, "active systemd user session"):
                preflight_cachyos(self.config("--t3code-desktop", "--no-ssh"))
            bus.assert_called_once_with(["systemctl", "--user", "show-environment"],
                                        capture_output=True, check=False)
        self.assertTrue(config.install_ssh)
        self.assertTrue(config.lan_access)
        software.assert_called_once_with(config)
        ssh.assert_called_once_with(config)
        firewall.assert_called_once_with(config)

    def test_preflight_rejects_no_new_privileges_for_package_upgrade(self):
        with tempfile.TemporaryDirectory() as home, \
                patch("lib.cachyos.is_cachyos", return_value=True), \
                patch("lib.cachyos.platform.machine", return_value="x86_64"), \
                patch("lib.cachyos.pwd.getpwnam", return_value=SimpleNamespace(pw_uid=1000, pw_dir=home)), \
                patch("lib.cachyos.os.geteuid", return_value=1000), \
                patch("lib.cachyos.os.path.expanduser", return_value=home), \
                patch.dict(os.environ, {"CODEX_HOME": ""}), \
                patch("lib.machine_state.detect_machine_type", return_value="hardware"), \
                patch("lib.cachyos.shutil.which", return_value="/usr/bin/mock"), \
                patch("lib.cachyos.open", mock_open(read_data=b"Name:\tpython\nNoNewPrivs:\t1\n"),
                      create=True) as status, \
                patch("common.cachyos_software.preflight_software") as software:
            with self.assertRaisesRegex(ValueError, "NoNewPrivs=1.*sudo.*Konsole"):
                preflight_cachyos(self.config("--no-ssh"))
            status.assert_called_once_with("/proc/self/status", "rb")
            software.assert_not_called()

            status.reset_mock()
            preflight_cachyos(self.config("--no-ssh", "--dry-run"))
            status.assert_not_called()

    def test_package_upgrade_syncs_and_upgrades_in_one_transaction(self):
        current_python = f"{sys.version_info.major}.{sys.version_info.minor}\n"
        with patch.object(steps, "run", side_effect=[
            subprocess.CompletedProcess([], 0),
            subprocess.CompletedProcess([], 0, stdout=current_python),
        ]) as run:
            steps.upgrade_cachyos_packages(self.config())
        self.assertEqual(run.call_args_list[0].args[0], ["sudo", "pacman", "-Syu", "--noconfirm"])
        self.assertTrue(run.call_args_list[0].kwargs["interactive"])
        self.assertTrue(run.call_args_list[0].kwargs["tee_output"])
        self.assertEqual(run.call_args_list[0].kwargs["env"]["LC_ALL"], "C.UTF-8")

    def test_failed_upgrade_skips_python_check_and_defers_recoverable_errors(self):
        from lib.package_update_errors import deferred_updates

        config = self.config()
        mirror_error = (
            'error: cachyos-extra-v3: signature from "CachyOS <admin@cachyos.org>" is invalid\n'
            "error: failed to synchronize all databases (unexpected error)\n"
        )
        with patch.object(steps, "run", return_value=subprocess.CompletedProcess([], 1, "", mirror_error)) as run, \
                patch.object(steps, "retry_pacman_upgrade_with_fallback", return_value=(None, None)) as retry, \
                patch("sys.stdout", new_callable=io.StringIO) as output:
            steps.upgrade_cachyos_packages(config)
        self.assertEqual(run.call_count, 1)
        retry.assert_called_once()
        deferred = deferred_updates(config)
        self.assertEqual(len(deferred), 1)
        self.assertEqual(deferred[0].scope, "system_packages")
        self.assertEqual(deferred[0].failure.category, "mirror_signature")
        self.assertEqual(deferred[0].failure.affected, ("cachyos-extra-v3",))
        self.assertIn("cachyos-extra-v3", output.getvalue())
        self.assertIn("Continuing setup with existing system packages", output.getvalue())

    def test_mirror_failure_recovers_via_temporary_fallback_and_checks_python(self):
        from lib.cachyos_pacman_fallback import FallbackSelection
        from lib.package_update_errors import deferred_updates

        config = self.config()
        current_python = f"{sys.version_info.major}.{sys.version_info.minor}\n"
        mirror_error = (
            'error: cachyos-extra-v3: signature from "CachyOS <admin@cachyos.org>" is invalid\n'
            "error: failed to synchronize all databases (unexpected error)\n"
        )
        selection = FallbackSelection(
            skipped_hosts=("mirror6.example.test",),
            selected_hosts={"cachyos-extra-v3": "cdn.example.test"},
            verified_repos=("cachyos-extra-v3",),
            probes=(),
            needs_fallback=True,
        )
        with patch.object(steps, "run", side_effect=[
            subprocess.CompletedProcess([], 1, "", mirror_error),
            subprocess.CompletedProcess([], 0, stdout=current_python),
        ]) as run, \
                patch.object(
                    steps,
                    "retry_pacman_upgrade_with_fallback",
                    return_value=(subprocess.CompletedProcess([], 0, "", ""), selection),
                ) as retry, \
                patch("sys.stdout", new_callable=io.StringIO) as output:
            steps.upgrade_cachyos_packages(config)
        self.assertEqual(run.call_count, 2)
        retry.assert_called_once()
        self.assertEqual(deferred_updates(config), ())
        self.assertIn("Bypassed unhealthy pacman mirror(s) (mirror6.example.test)", output.getvalue())
        self.assertIn("cdn.example.test", output.getvalue())
        self.assertIn("/etc/pacman.d/* were not modified", output.getvalue())

    def test_mirror_fallback_fatal_failure_stops_setup(self):
        mirror_error = (
            'error: cachyos-extra-v3: signature from "CachyOS <admin@cachyos.org>" is invalid\n'
        )
        disk_error = "error: Partition / too full: 500000 blocks needed\n"
        with patch.object(steps, "run", return_value=subprocess.CompletedProcess([], 1, "", mirror_error)), \
                patch.object(
                    steps,
                    "retry_pacman_upgrade_with_fallback",
                    return_value=(subprocess.CompletedProcess([], 1, "", disk_error), None),
                ), \
                self.assertRaisesRegex(RuntimeError, "disk space"):
            steps.upgrade_cachyos_packages(self.config())

    def test_local_fatal_upgrade_failure_stops_before_checking_python(self):
        for stderr, expected in (
            ("sudo: 3 incorrect password attempts\n", "elevate privileges"),
            ("error: Partition / too full: 500000 blocks needed\n", "disk space"),
            ("error: failed to initialize alpm library\n", "local package database"),
        ):
            with self.subTest(expected=expected), \
                    patch.object(steps, "run", return_value=subprocess.CompletedProcess([], 1, "", stderr)) as run, \
                    self.assertRaisesRegex(RuntimeError, expected):
                steps.upgrade_cachyos_packages(self.config())
            self.assertEqual(run.call_count, 1)

    def test_refresh_continues_when_pacman_sync_fails_and_required_packages_installed(self):
        config = self.config()
        sync_stderr = (
            'error: cachyos-extra-v3: signature from "CachyOS <admin@cachyos.org>" is invalid\n'
            "error: failed to synchronize all databases (unexpected error)\n"
        )
        installed_stdout = "\n".join([
            "ca-certificates", "curl", "git", "ripgrep", "base-devel", "pacman-contrib",
            "vim", "shellcheck", "github-cli",
        ]) + "\n"
        ran_later = []

        def fake_run(argv, **kwargs):
            if argv[:3] == ["sudo", "pacman", "-Syu"]:
                return subprocess.CompletedProcess(argv, 1, "", sync_stderr)
            if argv == ["pacman", "-Qq"]:
                return subprocess.CompletedProcess(argv, 0, installed_stdout, sync_stderr.splitlines()[0] + "\n")
            self.fail(f"Unexpected pacman invocation: {argv}")

        with patch("lib.cachyos.preflight_cachyos"), \
                patch("common.cachyos_t3.setup_completion_lock", return_value=nullcontext()), \
                patch("common.cachyos_t3.finalize_setup") as finalize, \
                patch("common.cachyos_reboot.report_reboot_notice"), \
                patch("lib.cachyos_refresh.save_successful_setup") as save, \
                patch.object(remote_setup.SetupReport, "include_disk_usage"), \
                patch.object(steps, "_home", return_value=Path("/home/human")), \
                patch.object(steps.shutil, "which", side_effect=lambda name, **kw: "/usr/bin/" + name), \
                patch.object(steps, "run", side_effect=fake_run), \
                patch.object(steps, "retry_pacman_upgrade_with_fallback", return_value=(None, None)), \
                patch.object(remote_setup, "get_steps_for_system_type", return_value=[
                    ("Updating CachyOS system packages (pacman -Syu)", steps.upgrade_cachyos_packages),
                    ("Installing missing workstation packages", steps.install_cachyos_packages),
                    ("Installing CachyOS workstation skills", lambda cfg: ran_later.append("skills")),
                    ("Saving successful local setup", steps.save_cachyos_setup),
                ]), \
                patch("sys.stdout", new_callable=io.StringIO) as output:
            self.assertEqual(remote_setup.run_cachyos_setup(config), 0)

        self.assertEqual(ran_later, ["skills"])
        save.assert_called_once_with(config)
        finalize.assert_called_once_with(config)
        transcript = output.getvalue()
        self.assertIn("Step finished with deferred update(s)", transcript)
        self.assertIn("Requested system packages already installed", transcript)
        self.assertIn("CachyOS coding setup complete with deferred upstream updates!", transcript)
        self.assertIn("Warnings (1):", transcript)
        self.assertNotIn("Errors (", transcript)

    def test_missing_package_after_deferred_upgrade_refuses_partial_upgrade(self):
        config = self.config()
        sync_stderr = 'error: cachyos-extra-v3: signature from "CachyOS <admin@cachyos.org>" is invalid\n'
        with patch.object(steps, "run", side_effect=[
            subprocess.CompletedProcess([], 1, "", sync_stderr),
            subprocess.CompletedProcess([], 0, "git\n", sync_stderr),
        ]) as run, \
                patch.object(steps, "retry_pacman_upgrade_with_fallback", return_value=(None, None)), \
                patch.object(steps, "_home", return_value=Path("/home/human")), \
                patch.object(steps.shutil, "which", return_value=None):
            steps.upgrade_cachyos_packages(config)
            with self.assertRaisesRegex(RuntimeError, "without risking a partial upgrade.*ca-certificates"):
                steps.install_cachyos_packages(config)
        self.assertEqual(run.call_count, 2)
        self.assertFalse(any("-S" in call.args[0] and "-Syu" not in call.args[0] for call in run.call_args_list))

    def test_upstream_agent_update_failure_continues_to_other_agents(self):
        config = self.config("--claude")
        updates = []

        def fake_update(tools, *, home):
            updates.append(tools[0])
            if tools[0] == "codex":
                return [{"status": "failed", "failure": "download_error", "before_version": "0.1.0", "after_version": "0.1.0", "rollback": True}]
            return [{"status": "updated", "before_version": "1.0.0", "after_version": "1.0.1"}]

        with patch.object(steps, "_home", return_value=Path("/home/human")), \
                patch.object(steps.shutil, "which", side_effect=lambda name, **kw: f"/home/human/.local/bin/{name}"), \
                patch.object(steps, "codex_update_supported", return_value=True), \
                patch("lib.agent.cli.update_agent_tools", side_effect=fake_update), \
                patch("sys.stdout", new_callable=io.StringIO) as output:
            steps.install_cachyos_agents(config)

        self.assertEqual(updates, ["codex", "claude"])
        self.assertIn("Upstream update failed for codex (download_error)", output.getvalue())

        with patch.object(steps, "_home", return_value=Path("/home/human")), \
                patch.object(steps.shutil, "which", return_value="/home/human/.local/bin/codex"), \
                patch.object(steps, "codex_update_supported", return_value=True), \
                patch("lib.agent.cli.update_agent_tools", return_value=[{
                    "status": "failed", "failure": "updater_exit", "before_version": "0.1.0",
                    "after_version": "0.1.0", "rollback": False, "rollback_failure": "verification",
                }]), \
                self.assertRaisesRegex(RuntimeError, "codex update failed"):
            steps.install_cachyos_agents(self.config())

    def test_python_minor_upgrade_requires_fresh_setup_process(self):
        upgraded_python = f"{sys.version_info.major}.{sys.version_info.minor + 1}\n"
        with patch.object(steps, "run", side_effect=[
            subprocess.CompletedProcess([], 0),
            subprocess.CompletedProcess([], 0, stdout=upgraded_python),
        ]), self.assertRaisesRegex(RuntimeError, "Rerun setup with the updated Python"):
            steps.upgrade_cachyos_packages(self.config())

    def test_package_install_retains_installed_packages_and_never_syncs(self):
        with patch.object(steps, "run", side_effect=[
            subprocess.CompletedProcess([], 0, "git\n", ""),
            subprocess.CompletedProcess([], 0),
            subprocess.CompletedProcess([], 0, "git\ngithub-cli\n", ""),
        ]) as run, \
             patch.object(steps.os, "geteuid", return_value=1000):
            steps.install_missing_packages(["git", "github-cli", "git"])
        self.assertEqual([call.args[0] for call in run.call_args_list], [
            ["pacman", "-Qq"],
            ["sudo", "pacman", "-S", "--needed", "--noconfirm", "--", "github-cli"],
            ["pacman", "-Qq"],
        ])
        self.assertTrue(run.call_args_list[1].kwargs["interactive"])

    def test_package_failure_stops_with_recovery_instructions(self):
        with patch.object(steps, "run", side_effect=[
            subprocess.CompletedProcess([], 0, "git\n", ""),
            subprocess.CompletedProcess([], 1),
        ]), \
             self.assertRaisesRegex(RuntimeError, "Could not resolve host.*update CachyOS"):
            steps.install_missing_packages(["github-cli"])

    def test_pacman_query_failure_does_not_trigger_installation(self):
        result = subprocess.CompletedProcess([], 1, "", "could not open database")
        with patch.object(steps, "run", return_value=result) as run, \
             self.assertRaisesRegex(RuntimeError, "Could not read the installed pacman package list"):
            steps.install_missing_packages(["git"])
        run.assert_called_once()

    def test_pacman_success_with_skipped_package_stops_setup(self):
        inventory = subprocess.CompletedProcess([], 0, "git\n", "")
        with patch.object(steps, "run", side_effect=[inventory, subprocess.CompletedProcess([], 0), inventory]), \
             self.assertRaisesRegex(RuntimeError, "requested packages are missing: github-cli"):
            steps.install_missing_packages(["git", "github-cli"])

    def test_package_input_validated_before_commands(self):
        with patch.object(steps, "run") as run, self.assertRaises(ValueError):
            steps.install_missing_packages(["git;touch /tmp/unwanted"])
        run.assert_not_called()

    def test_coding_baseline_includes_vim_and_shellcheck_when_missing(self):
        config = self.config()
        with patch.object(steps, "_home", return_value=Path("/home/human")), \
                patch.object(steps.shutil, "which", return_value=None):
            self.assertTrue({"vim", "shellcheck"} <= set(steps.cachyos_packages(config)))
        with patch.object(steps, "_home", return_value=Path("/home/human")), \
                patch.object(steps.shutil, "which", return_value="/usr/bin/existing"):
            self.assertFalse({"vim", "shellcheck"} & set(steps.cachyos_packages(config)))

    def test_native_graphics_flags_select_cachyos_packages(self):
        config = self.config(
            "--gaming", "--sunshine", "--moonlight", "--obs", "--blender",
            "--kdenlive", "--krita", "--inkscape", "--scribus", "--audacity",
            "--ardour", "--lmms", "--freecad", "--kicad", "--shotcut", "--gimp",
            "--remmina", "--sysadmin-tools",
        )
        with patch.object(steps, "_home", return_value=Path("/home/human")), \
             patch.object(steps.shutil, "which", return_value=None):
            packages = steps.cachyos_packages(config)
        self.assertIn("cachyos-gaming-meta", packages)
        self.assertIn("cachyos-gaming-applications", packages)
        self.assertIn("sunshine", packages)
        self.assertIn("libva-utils", packages)
        self.assertIn("moonlight-qt", packages)
        self.assertIn("obs-studio", packages)
        self.assertIn("blender", packages)
        self.assertIn("kdenlive", packages)
        self.assertIn("krita", packages)
        for package in (
            "inkscape", "scribus", "audacity", "ardour", "lmms", "freecad",
            "kicad", "shotcut", "gimp", "remmina", "freerdp", "libvncserver",
            "spice-gtk", "gtk-vnc", "libsecret", "nmap", "tcpdump", "bind",
            "virt-manager", "wireshark-qt",
        ):
            self.assertIn(package, packages)

    def test_av_tools_fill_partial_ffmpeg_installations(self):
        config = self.config("--av-tools")
        for missing in ({"ffprobe"}, {"ffmpeg"}, {"ffmpeg", "ffprobe"}, set()):
            with self.subTest(missing=missing), patch.object(steps, "_home", return_value=Path("/home/human")), \
                    patch.object(steps.shutil, "which", side_effect=lambda name, **kw:
                                 None if name in missing else "/fixture/" + name):
                self.assertEqual(steps.cachyos_packages(config).count("ffmpeg"), int(bool(missing)))

    def test_media_and_graphics_bundles_include_all_promised_commands(self):
        config = self.config("--av-tools", "--gl-tools")
        with patch.object(steps, "_home", return_value=Path("/home/human")), \
                patch.object(steps.shutil, "which", return_value=None):
            packages = steps.cachyos_packages(config)
        self.assertIn("perl-image-exiftool", packages)
        self.assertIn("apitrace", packages)
        for missing in ("exiftool", "apitrace"):
            with patch.object(steps, "_home", return_value=Path("/home/human")), \
                    patch.object(steps.shutil, "which", side_effect=lambda name, **kw: None if name == missing else "/usr/bin/" + name), \
                    patch.object(steps, "_user_run", return_value=subprocess.CompletedProcess([], 0, "version\n", "")), \
                    self.assertRaisesRegex(RuntimeError, missing):
                steps.report_cachyos_readiness(config)

    def test_desktop_skill_is_retained_when_mode_flags_are_omitted(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            marker = home / ".local/share/basaltwater/cachyos-t3/desktop-mode"
            marker.parent.mkdir(parents=True)
            marker.write_text(steps._MARKER + "\n")
            with patch.object(steps, "_home", return_value=home), \
                    patch.object(steps, "install_managed_agent_skills") as install:
                steps.install_cachyos_skills(self.config())
            self.assertIn(steps.CACHYOS_T3_SKILL, install.call_args.args[2])

    def test_t3_skill_detection_uses_the_effective_unit_config_root(self):
        for configured in (None, "", "custom config"):
            with self.subTest(configured=configured), tempfile.TemporaryDirectory() as temporary:
                home = Path(temporary)
                root = home / configured if configured else home / ".config"
                unit = root / "systemd/user" / steps.T3_SERVICE
                unit.parent.mkdir(parents=True)
                environment = dict(os.environ)
                environment.pop("XDG_CONFIG_HOME", None)
                if configured is not None:
                    environment["XDG_CONFIG_HOME"] = str(root) if configured else ""
                with patch.dict(os.environ, environment, clear=True), \
                        patch.object(steps, "_home", return_value=home), \
                        patch.object(steps, "run") as run, \
                        patch.object(steps, "install_managed_agent_skills") as install:
                    unit.write_text(steps._MARKER + "\n")
                    steps.install_cachyos_skills(self.config())
                    self.assertIn(steps.CACHYOS_T3_SKILL, install.call_args.args[2])
                    unit.write_text("personal service\n")
                    steps.install_cachyos_skills(self.config())
                    self.assertNotIn(steps.CACHYOS_T3_SKILL, install.call_args.args[2])
                    unit.unlink()
                    if configured:
                        default = home / ".config/systemd/user" / steps.T3_SERVICE
                        default.parent.mkdir(parents=True)
                        default.write_text(steps._MARKER + "\n")
                    steps.install_cachyos_skills(self.config())
                    self.assertNotIn(steps.CACHYOS_T3_SKILL, install.call_args.args[2])
                    run.assert_not_called()

    def test_t3_skill_detection_rejects_unsafe_unit_paths(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            root = home / "custom"
            with patch.object(steps, "_home", return_value=home), \
                    patch.object(steps, "run") as run, \
                    patch.object(steps, "install_managed_agent_skills") as install:
                with patch.dict(os.environ, {"XDG_CONFIG_HOME": "relative"}), \
                        self.assertRaisesRegex(ValueError, "absolute"):
                    steps.install_cachyos_skills(self.config())
                unit = root / "systemd/user" / steps.T3_SERVICE
                unit.parent.mkdir(parents=True)
                outside = home / "personal.service"
                outside.write_text(steps._MARKER + "\n")
                unit.symlink_to(outside)
                with patch.dict(os.environ, {"XDG_CONFIG_HOME": str(root)}), \
                        self.assertRaisesRegex(ValueError, "Unsafe T3 user-unit file"):
                    steps.install_cachyos_skills(self.config())
                unit.unlink()
                unit.write_text(steps._MARKER + "\n")
                with patch.dict(os.environ, {"XDG_CONFIG_HOME": str(root)}), \
                        patch.object(steps.os, "getuid", return_value=os.getuid() + 1), \
                        self.assertRaisesRegex(ValueError, "ownership"):
                    steps.install_cachyos_skills(self.config())
                install.assert_not_called()
                run.assert_not_called()
                self.assertEqual(outside.read_text(), steps._MARKER + "\n")

    def test_native_graphics_flags_round_trip_and_reject_other_profiles(self):
        config = self.config(
            "--gaming", "--sunshine", "--moonlight", "--obs", "--blender",
            "--kdenlive", "--krita", "--inkscape", "--scribus", "--audacity",
            "--ardour", "--lmms", "--freecad", "--kicad", "--shotcut", "--gimp",
            "--remmina", "--sysadmin-tools",
        )
        self.assertIn("--gaming", config.to_remote_args())
        self.assertIn("--sunshine", config.to_setup_command())
        self.assertTrue(config.to_dict()["install_moonlight"])
        self.assertTrue(config.to_dict()["install_obs"])
        self.assertIn("--krita", config.to_remote_args())
        self.assertIn("--lmms", config.to_setup_command())
        self.assertTrue(config.to_dict()["install_sysadmin_tools"])
        with self.assertRaisesRegex(ValueError, "requires the agent_cachyos profile"):
            SetupConfig(
                host="example.com",
                username="human",
                system_type="server_lite",
                install_sunshine=True,
            )
        with self.assertRaisesRegex(ValueError, "requires the agent_cachyos profile"):
            SetupConfig(
                host="example.com",
                username="human",
                system_type="server_lite",
                install_lmms=True,
            )

    def test_native_streaming_readiness_checks_commands(self):
        config = self.config(
            "--sunshine", "--moonlight", "--obs", "--blender", "--kdenlive", "--krita",
            "--inkscape", "--scribus", "--audacity", "--ardour", "--lmms", "--freecad",
            "--kicad", "--shotcut", "--gimp", "--remmina", "--sysadmin-tools",
        )
        with patch.object(steps, "_home", return_value=Path("/home/human")), \
             patch.object(
                 steps.shutil,
                 "which",
                 side_effect=lambda name, **kwargs: "/usr/bin/" + name,
             ), \
             patch.object(
                 steps,
                 "run",
                 return_value=subprocess.CompletedProcess([], 0, "version\n"),
             ):
            steps.report_cachyos_readiness(config)

    def test_existing_agents_are_not_updated(self):
        with patch.object(steps, "_home", return_value=Path("/home/human")), \
             patch.object(steps.shutil, "which", return_value="/usr/bin/codex"), \
             patch.object(steps, "run") as run:
            steps.install_cachyos_agents(self.config())
        run.assert_not_called()

    def test_user_commands_close_stdin_and_disable_prompts(self):
        with patch.object(steps, "run") as run:
            steps._user_run(["git", "--version"], Path("/home/human"))
        command = run.call_args.args[0]
        self.assertIn("GIT_TERMINAL_PROMPT=0", command)
        self.assertEqual(run.call_args.kwargs["input_data"], "")

    def test_user_managed_agents_are_updated(self):
        with patch.object(steps, "_home", return_value=Path("/home/human")), \
             patch.object(
                 steps.shutil,
                 "which",
                 return_value="/home/human/.local/bin/codex",
             ), \
             patch(
                 "lib.agent.cli.update_agent_tools",
                 return_value=[{"status": "updated"}],
             ) as update:
            steps.install_cachyos_agents(self.config())
        update.assert_called_once_with(["codex"], home="/home/human")

    def test_opencode_v1_uses_the_same_major_upgrade_on_cachyos(self):
        config = SimpleNamespace(selected_agent_tools=lambda: ["opencode"], username="human")
        with (
            tempfile.TemporaryDirectory() as home,
            patch.object(steps, "_home", return_value=Path(home)),
            patch.object(steps.shutil, "which", return_value=str(Path(home) / ".opencode/bin/opencode")),
            patch.object(steps, "_user_run", return_value=SimpleNamespace(stdout="1.19.6")),
            patch.object(steps, "install_vendor_tool", return_value=0) as install,
            patch("lib.agent.cli.agent_install_environment", return_value={"HOME": home}),
            patch("lib.agent.cli.update_agent_tools") as update,
        ):
            steps.install_cachyos_agents(config)
            update.assert_not_called()
            install.assert_called_once_with("opencode", accept_vendor_channel=True, non_interactive=True,
                                            environment={"HOME": home})

    def test_new_agent_installers_are_non_interactive(self):
        with patch.object(steps, "_home", return_value=Path("/home/human")), \
             patch.object(steps.shutil, "which", side_effect=[
                 None, "/home/human/.local/bin/codex",
             ]), \
             patch.object(steps, "install_vendor_tool", return_value=0) as install, \
             patch("lib.agent.cli.agent_install_environment", return_value={"HOME": "/home/human"}):
            steps.install_cachyos_agents(self.config())
        install.assert_called_once_with(
            "codex", accept_vendor_channel=True, non_interactive=True,
            environment={"HOME": "/home/human"},
        )

    def test_antigravity_installs_skills_before_t3_without_other_provider_defaults(self):
        for provider in (None, "codex", "claude", "opencode"):
            with self.subTest(provider=provider):
                args = ["setup", "agent_cachyos", "localhost", "human", "--antigravity", "--t3code-desktop"]
                if provider:
                    args.append("--" + provider)
                config = cachyos_config_from_args(self.parser.parse_args(args))
                plan = [function for _, function in get_steps_for_system_type(config)]
                self.assertIn(steps.install_cachyos_agents, plan)
                self.assertIn(steps.install_cachyos_t3_desktop, plan)
                self.assertLess(plan.index(steps.install_cachyos_skills), plan.index(steps.install_cachyos_t3_desktop))
                self.assertEqual(steps.configure_cachyos_agent_context in plan, provider is not None)
                if provider:
                    self.assertLess(plan.index(steps.configure_cachyos_agent_context), plan.index(steps.install_cachyos_skills))

    def test_antigravity_uses_vendor_install_once_and_probes_without_updating(self):
        config = self.config("--antigravity", "--no-agent-tool", "codex", "--t3code-desktop")
        self.assertEqual(config.selected_agent_tools(), ["gh", "antigravity"])
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            executable = str(home / ".local/bin/agy")
            with patch.object(steps, "_home", return_value=home), \
                    patch.object(steps.shutil, "which", side_effect=[None, executable, executable]) as which, \
                    patch.object(steps, "install_vendor_tool", return_value=0) as install, \
                    patch("lib.agent.cli.agent_install_environment", return_value={"HOME": directory}), \
                    patch("lib.agent.cli.update_agent_tools") as update:
                steps.install_cachyos_agents(config)
                steps.install_cachyos_agents(config)
            install.assert_called_once_with(
                "antigravity", accept_vendor_channel=True, non_interactive=True, environment={"HOME": directory},
            )
            update.assert_not_called()
            self.assertEqual([call.args[0] for call in which.call_args_list], ["agy"] * 3)
            with patch.object(steps, "_user_run", return_value=subprocess.CompletedProcess(
                [], 0, "agy 1.5.27\n", "vendor warning\n",
            )) as probe:
                self.assertTrue(steps._verify_command_version("agy", executable, home))
                self.assertEqual(probe.call_args.args[0], [executable, "--version"])
                self.assertEqual(probe.call_args.kwargs["env"]["AGY_CLI_DISABLE_AUTO_UPDATE"], "true")

    def test_setup_reconciles_user_cache(self):
        config = self.config()
        with tempfile.TemporaryDirectory() as home, \
                patch.object(steps, "_home", return_value=Path(home)), \
                patch("common.setup_maintenance.run_user_cache_maintenance") as reconcile:
            steps.reconcile_cachyos_user_cache(config)
        reconcile.assert_called_once_with(config)

    def test_cache_failure_is_not_reported_as_complete(self):
        with patch("common.setup_maintenance.run_user_cache_maintenance", return_value=False), \
                self.assertRaisesRegex(RuntimeError, "no automatic cache retry"):
            steps.reconcile_cachyos_user_cache(self.config())

    def test_lfs_initializes_only_missing_filters_without_hooks(self):
        values = {"filter.lfs.smudge": "custom smudge\n", "filter.lfs.required": "false\n"}
        def command(argv, home, **kwargs):
            self.assertEqual(kwargs["cwd"], "/")
            if "--get-all" in argv:
                value = values.get(argv[-1])
                return subprocess.CompletedProcess(argv, 0 if value else 1, value or "", "")
            return subprocess.CompletedProcess(argv, 0, "", "")
        with patch.object(steps, "_home", return_value=Path("/home/human")), \
                patch.object(steps, "_user_run", side_effect=command) as run:
            steps.configure_cachyos_git_lfs(self.config("--git-lfs"))
        writes = [call.args[0] for call in run.call_args_list if "--add" in call.args[0]]
        self.assertEqual(writes, [
            ["git", "config", "--global", "--add", "filter.lfs.clean", "git-lfs clean -- %f"],
            ["git", "config", "--global", "--add", "filter.lfs.process", "git-lfs filter-process"],
        ])

    def test_lfs_query_errors_do_not_overwrite_configuration(self):
        with patch.object(steps, "_home", return_value=Path("/home/human")), \
                patch.object(steps, "_user_run", return_value=subprocess.CompletedProcess([], 3, "", "private")) as run, \
                self.assertRaisesRegex(RuntimeError, "Cannot read Git configuration"):
            steps.configure_cachyos_git_lfs(self.config("--git-lfs"))
        self.assertEqual(run.call_count, 1)

    def test_lfs_configuration_follows_package_installation(self):
        with patch.object(steps, "cachyos_packages", return_value=["git-lfs"]), \
                patch.object(steps, "install_missing_packages") as packages, \
                patch.object(steps, "configure_cachyos_git_lfs") as configure:
            config = self.config("--git-lfs")
            steps.install_cachyos_packages(config)
            packages.assert_called_once_with(["git-lfs"])
            configure.assert_called_once_with(config)
            configure.reset_mock()
            steps.install_cachyos_packages(self.config())
            configure.assert_not_called()

    def test_readiness_warns_about_identity_without_disclosing_values(self):
        def command(argv, home, **kwargs):
            code = 128 if "GIT_AUTHOR_IDENT" in argv else 0
            return subprocess.CompletedProcess(argv, code, "private identity", "private error")
        with patch.object(steps, "_home", return_value=Path("/home/human")), \
                patch.object(steps.shutil, "which", side_effect=lambda name, **kw: "/usr/bin/" + name), \
                patch.object(steps, "_user_run", side_effect=command), \
                patch("sys.stdout", new_callable=io.StringIO) as output:
            steps.report_cachyos_readiness(self.config())
        self.assertIn("commits may fail", output.getvalue())
        self.assertNotIn("private", output.getvalue())

    def test_readiness_rejects_empty_lfs_filters(self):
        with patch.object(steps, "_home", return_value=Path("/home/human")), \
                patch.object(steps.shutil, "which", side_effect=lambda name, **kw: "/usr/bin/" + name), \
                patch.object(steps, "_user_run", return_value=subprocess.CompletedProcess([], 0, "", "")), \
                self.assertRaisesRegex(RuntimeError, "filters are incomplete"):
            steps.report_cachyos_readiness(self.config("--git-lfs"))

    def test_go_readiness_uses_the_go_version_subcommand(self):
        with patch.object(steps, "_home", return_value=Path("/home/human")), \
             patch.object(steps.shutil, "which", side_effect=lambda name, **kwargs: "/usr/bin/" + name), \
             patch.object(steps, "run", return_value=subprocess.CompletedProcess([], 0, "version\n")) as run:
            steps.report_cachyos_readiness(self.config("--go"))
        self.assertIn(["/usr/bin/go", "version"], [call.args[0][-2:] for call in run.call_args_list])

    def test_readiness_rejects_missing_selected_language_commands(self):
        for command in ("node", "npm", "pnpm", "python", "uv"):
            with self.subTest(command=command), \
                    patch.object(steps, "_home", return_value=Path("/home/human")), \
                    patch.object(steps.shutil, "which", side_effect=lambda name, **kw:
                                 None if name == command else "/usr/bin/" + name), \
                    patch.object(steps, "_user_run", return_value=subprocess.CompletedProcess([], 0, "version\n")), \
                    self.assertRaisesRegex(RuntimeError, f"Requested command missing: {command}"):
                steps.report_cachyos_readiness(self.config("--node", "--python"))

    def test_readiness_warns_when_a_version_probe_cannot_start_or_times_out(self):
        def run(argv, home, **kwargs):
            if argv == ["/usr/bin/git", "--version"]:
                raise PermissionError(13, "private detail")
            if argv == ["/usr/bin/codex", "--version"]:
                raise CommandTimeoutError("codex --version", kwargs["timeout"], stderr="private detail")
            if argv == ["/usr/bin/rg", "--version"]:
                return subprocess.CompletedProcess(
                    argv, 127, "", "/usr/bin/rg: error while loading shared libraries: "
                    "libexample.so: cannot open shared object file: Permission denied\n",
                )
            return subprocess.CompletedProcess(argv, 0, "version\n", "")

        with patch.object(steps, "_home", return_value=Path("/home/human")), \
                patch.object(steps.shutil, "which", side_effect=lambda name, **kw: "/usr/bin/" + name), \
                patch.object(steps, "_user_run", side_effect=run) as probe, \
                patch("sys.stdout", new_callable=io.StringIO) as output:
            steps.report_cachyos_readiness(self.config("--git-lfs"))

        self.assertTrue(all(call.args[0][-1] == "--version" for call in probe.call_args_list))
        self.assertIn("git failed its version check (could not start, OS error 13)", output.getvalue())
        self.assertIn("codex failed its version check (timed out after 30 seconds)", output.getvalue())
        self.assertIn("rg failed its version check (exit status 127)", output.getvalue())
        self.assertIn("git-lfs: executable verified", output.getvalue())
        self.assertNotIn("private detail", output.getvalue())
        self.assertNotIn("missing shared library", output.getvalue())

    def test_account_probe_timeouts_warn_without_disclosing_output_or_aborting_setup(self):
        def run(argv, home, **kwargs):
            if argv[-1] in ("GIT_AUTHOR_IDENT", "status"):
                raise CommandTimeoutError(argv[-1], kwargs["timeout"], stderr="private detail")
            return subprocess.CompletedProcess(argv, 0, "version\n", "")

        with patch.object(steps, "_home", return_value=Path("/home/human")), \
                patch.object(steps.shutil, "which", side_effect=lambda name, **kw: "/usr/bin/" + name), \
                patch.object(steps, "_user_run", side_effect=run), \
                patch("sys.stdout", new_callable=io.StringIO) as output:
            steps.report_cachyos_readiness(self.config())
        self.assertIn("commits may fail", output.getvalue())
        self.assertIn("codex login status", output.getvalue())
        self.assertNotIn("private detail", output.getvalue())

    def test_readiness_uses_last_lfs_value_and_preserves_empty_overrides(self):
        with patch.object(steps, "_home", return_value=Path("/home/human")), \
                patch.object(steps.shutil, "which", side_effect=lambda name, **kw: "/usr/bin/" + name), \
                patch.object(steps, "_user_run", return_value=subprocess.CompletedProcess([], 0, "version\n", "")) as run, \
                patch.object(steps, "_git_config_values", return_value=["system default", ""]):
            steps.configure_cachyos_git_lfs(self.config("--git-lfs"))
            run.assert_not_called()
            with self.assertRaisesRegex(RuntimeError, "resolve empty overrides"):
                steps.report_cachyos_readiness(self.config("--git-lfs"))

        with patch.object(steps, "_home", return_value=Path("/home/human")), \
                patch.object(steps.shutil, "which", side_effect=lambda name, **kw: "/usr/bin/" + name), \
                patch.object(steps, "_user_run", return_value=subprocess.CompletedProcess([], 0, "version\n", "")), \
                patch.object(steps, "_git_config_values", return_value=["", "custom filter"]):
            steps.report_cachyos_readiness(self.config("--git-lfs"))

    def test_shell_setup_is_additive_and_idempotent(self):
        for shell in ("bash", "zsh", "fish"):
            with self.subTest(shell=shell), tempfile.TemporaryDirectory() as home:
                rc = Path(home) / (".bashrc" if shell == "bash" else ".zshrc")
                rc.write_text("# personal configuration\n")
                steps.configure_cachyos_shell(home, shell)
                contents = rc.read_text()
                steps.configure_cachyos_shell(home, shell)
                self.assertEqual(rc.read_text(), contents)
                self.assertTrue(contents.startswith("# personal configuration\n"))

    def test_skill_selection_removes_managed_vm_skills_preserves_personal(self):
        with tempfile.TemporaryDirectory() as home:
            account = SimpleNamespace(pw_dir=home, pw_uid=os.getuid(), pw_gid=os.getgid())
            skill_root = Path(home) / ".agents/skills"
            for name, content in (("basaltwater-desktop", "managed-by: basaltwater\n"),
                                  ("basaltwater-vm-triage", "personal content\n")):
                (skill_root / name).mkdir(parents=True)
                (skill_root / name / "SKILL.md").write_text(content)
            with patch("common.agent_steps.pwd.getpwnam", return_value=account), \
                 patch("common.agent_steps.os.chown"), \
                 patch.dict(os.environ, {"XDG_CONFIG_HOME": str(Path(home) / ".config")}):
                steps.install_cachyos_skills(self.config())
            self.assertFalse((skill_root / "basaltwater-desktop/SKILL.md").exists())
            self.assertEqual((skill_root / "basaltwater-vm-triage/SKILL.md").read_text(), "personal content\n")
            for name in steps.CACHYOS_SKILLS:
                self.assertTrue((skill_root / name / "SKILL.md").is_file())
            for name in ("blender.md", "media.md"):
                self.assertTrue((skill_root / "basaltwater-cachyos-desktop/references" / name).is_file())
            self.assertFalse((skill_root / steps.CACHYOS_T3_SKILL).exists())

    def test_existing_repository_is_checked_but_never_pulled(self):
        with tempfile.TemporaryDirectory() as home:
            (Path(home) / "repos/project/.git").mkdir(parents=True)
            url = "https://github.com/example/project.git"
            results = [subprocess.CompletedProcess([], 0, str(Path(home) / "repos/project") + "\n"),
                       subprocess.CompletedProcess([], 0, url + "\n"),
                       subprocess.CompletedProcess([], 0, str(Path(home) / "repos/project/.git") + "\n")]
            with patch.object(steps, "_home", return_value=Path(home)), \
                 patch.object(steps, "run", side_effect=results) as run:
                steps.prepare_cachyos_workspace(self.config("--repo", url))
                self.assertEqual(run.call_count, 3)
                self.assertEqual(run.call_args.args[0][-2:], ["rev-parse", "--absolute-git-dir"])

    def test_existing_destination_cannot_inherit_parent_repository(self):
        with tempfile.TemporaryDirectory() as home:
            destination = Path(home) / "repos/project"
            destination.mkdir(parents=True)
            personal = destination / "personal.txt"
            personal.write_text("keep me\n")
            with patch.object(steps, "_home", return_value=Path(home)), \
                 patch.object(steps, "run", return_value=subprocess.CompletedProcess(
                     [], 0, str(destination.parent) + "\n")) as run:
                with self.assertRaisesRegex(ValueError, "not a repository root"):
                    steps.prepare_cachyos_workspace(self.config(
                        "--repo", "https://github.com/example/project.git"))
            self.assertEqual(run.call_count, 1)
            self.assertEqual(personal.read_text(), "keep me\n")

    def test_unwritable_workspace_fails_before_cloning(self):
        with tempfile.TemporaryDirectory() as home, \
                patch.object(steps, "_home", return_value=Path(home)), \
                patch("lib.validation.os.access", return_value=False), \
                patch.object(steps, "_user_run") as run, \
                self.assertRaisesRegex(ValueError, "not writable"):
            steps.prepare_cachyos_workspace(self.config("--repo", "https://github.com/example/project.git"))
        run.assert_not_called()



if __name__ == "__main__":
    unittest.main()

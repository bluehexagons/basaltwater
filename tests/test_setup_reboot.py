"""Safety and recovery tests for the optional post-setup restart workflow."""

from __future__ import annotations

from contextlib import contextmanager, nullcontext, redirect_stdout
import fcntl
import io
import json
from pathlib import Path
import shlex
import subprocess
import tempfile
import unittest
from unittest.mock import ANY, MagicMock, patch

import basaltwater
from lib.config import SetupConfig
from lib.proxmox.maintenance import ProxmoxMaintenanceReport
from lib.state_read import StateReadError
from lib import setup_reboot
from lib.proxmox import vm_restart as proxmox_vm_restart
from lib import maintenance_lock as scheduled


OLD_BOOT_ID = "12345678-1234-4234-8234-123456789abc"
NEW_BOOT_ID = "87654321-4321-4321-8321-cba987654321"
RESTART_UNIT = "basaltwater-setup-reboot-58343ea9a904"


def _config(**options: object) -> SetupConfig:
    return SetupConfig(**{
        "host": "example.test", "username": "admin", "system_type": "server_web",
        **options,
    })


def _result(stdout: str = "", returncode: int = 0) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(["ssh"], returncode, stdout, "")


class RestartStatusTests(unittest.TestCase):
    def test_clear_and_unsupported_targets_do_not_inspect_proxmox(self) -> None:
        with (
            patch.object(setup_reboot.os.path, "isfile", return_value=False),
            patch.object(setup_reboot, "can_restart_system") as capability,
            patch.object(setup_reboot.shutil, "which") as which,
        ):
            self.assertEqual(setup_reboot._local_restart_status(), "clear")
            capability.assert_not_called()
            which.assert_not_called()

        with (
            patch.object(setup_reboot.os.path, "isfile", return_value=True),
            patch.object(setup_reboot, "can_restart_system", return_value=False),
            patch.object(setup_reboot.shutil, "which") as which,
        ):
            self.assertEqual(setup_reboot._local_restart_status(), "unsupported")
            which.assert_not_called()

    def test_proxmox_is_detected_from_target_files_or_tools(self) -> None:
        for directory, binary, expected in (
            (False, None, "needed"),
            (True, None, "needed-proxmox"),
            (False, "/usr/bin/pveversion", "needed-proxmox"),
        ):
            with (
                self.subTest(directory=directory, binary=binary),
                patch.object(setup_reboot.os.path, "isfile", return_value=True),
                patch.object(setup_reboot.os.path, "isdir", return_value=directory),
                patch.object(setup_reboot, "can_restart_system", return_value=True),
                patch.object(setup_reboot.shutil, "which", return_value=binary),
            ):
                self.assertEqual(setup_reboot._local_restart_status(), expected)

    def test_remote_probe_uses_shared_target_checks(self) -> None:
        with patch.object(setup_reboot, "_ssh_result", return_value=_result("needed-proxmox\n")) as ssh:
            self.assertEqual(setup_reboot._restart_status(_config()), "needed-proxmox")
        command = shlex.split(ssh.call_args.args[1])
        self.assertEqual(command[:2], ["python3", "-c"])
        self.assertIn("from lib.setup_reboot import _local_restart_status", command[2])

    def test_unknown_failed_and_timed_out_probes_fail_closed(self) -> None:
        for result in (_result("garbage"), _result("needed", returncode=255)):
            with self.subTest(result=result), patch.object(setup_reboot, "_ssh_result", return_value=result):
                self.assertIsNone(setup_reboot._restart_status(_config()))
        with patch.object(setup_reboot, "_ssh_result", side_effect=subprocess.TimeoutExpired("ssh", 30)):
            self.assertIsNone(setup_reboot._restart_status(_config()))

    def test_invalid_local_state_stops_restart_with_an_error(self) -> None:
        output = io.StringIO()
        with (
            patch.object(setup_reboot.os.path, "isfile", return_value=True),
            patch.object(setup_reboot, "can_restart_system", side_effect=StateReadError("/state/machine.json", "invalid")),
            patch.object(setup_reboot, "_request_restart") as request,
            redirect_stdout(output),
        ):
            self.assertEqual(setup_reboot.restart_after_setup(_config(host="localhost")), 1)
        request.assert_not_called()
        self.assertIn("Error checking restart status", output.getvalue())

    def test_ssh_probe_preserves_strict_trust_and_root_control_connection(self) -> None:
        with (
            patch.object(setup_reboot, "get_ssh_control_path", return_value="/private/control.sock") as control,
            patch.object(setup_reboot, "ssh_batch_mode", return_value=True),
            patch("lib.ssh_utils.get_workspace_known_hosts_path", return_value="/private/known_hosts"),
            patch.object(setup_reboot, "run", return_value=_result()) as run,
        ):
            config = _config(ssh_key="/keys/private")
            setup_reboot._ssh_result(config, "read-only-command", timeout=12)
        control.assert_called_once_with(config.host, "root", config.ssh_key)
        command = run.call_args.args[0]
        self.assertIn("StrictHostKeyChecking=yes", command)
        self.assertIn("UserKnownHostsFile=/private/known_hosts", command)
        self.assertIn("BatchMode=yes", command)
        self.assertIn("ControlPath=/private/control.sock", command)
        self.assertEqual(command[-2:], ["root@example.test", "read-only-command"])
        self.assertEqual(run.call_args.kwargs["timeout"], 12)


class SetupSSHAuthenticationTests(unittest.TestCase):
    def test_captured_checks_preserve_terminal_only_for_interactive_authentication(self) -> None:
        config = _config(hosted_node="pve.example.test")
        commands = (
            ("provider", lambda: proxmox_vm_restart._provider_command(config, "probe"), 30),
            ("guest drain", lambda: proxmox_vm_restart._drain_guest(config), 30),
            ("restart check", lambda: setup_reboot._ssh_result(config, "probe"), 30),
            ("readiness poll", lambda: setup_reboot._ssh_result(config, "probe", timeout=7), 7),
        )
        for interactive in (True, False):
            for name, invoke, timeout in commands:
                with (
                    self.subTest(interactive=interactive, command=name),
                    patch("lib.ssh_utils.sys.stdin.isatty", return_value=interactive),
                    patch("lib.ssh_utils.get_workspace_known_hosts_path", return_value="/workspace/known_hosts"),
                    patch.object(proxmox_vm_restart, "get_ssh_control_path", return_value="/private/provider.sock"),
                    patch.object(setup_reboot, "get_ssh_control_path", return_value="/private/guest.sock"),
                    patch("lib.remote_utils._dry_run", False),
                    patch("lib.remote_utils.subprocess.Popen") as popen,
                ):
                    process = popen.return_value
                    process.communicate.return_value = ("probe result", "")
                    process.returncode = 0
                    invoke()

                    argv = popen.call_args.args[0]
                    self.assertIn("BatchMode=no" if interactive else "BatchMode=yes", argv)
                    self.assertIn("StrictHostKeyChecking=yes", argv)
                    self.assertEqual(popen.call_args.kwargs["start_new_session"], not interactive)
                    self.assertEqual(popen.call_args.kwargs["stdout"], subprocess.PIPE)
                    self.assertEqual(popen.call_args.kwargs["stderr"], subprocess.PIPE)
                    expected_timeout = None if interactive and name != "readiness poll" else timeout
                    process.communicate.assert_called_once_with(input=None, timeout=expected_timeout)


class RestartWorkflowTests(unittest.TestCase):
    def setUp(self) -> None:
        self.control = self.enterContext(patch.object(setup_reboot, "get_ssh_control_path", return_value="/root/control.sock"))
        self.enterContext(patch.object(setup_reboot.secrets, "token_hex", return_value="58343ea9a904"))
        self.status = self.enterContext(patch.object(setup_reboot, "_restart_status", return_value="needed"))
        self.request = self.enterContext(patch.object(setup_reboot, "_request_restart", return_value=True))
        self.boot = self.enterContext(patch.object(setup_reboot, "_boot_id", return_value=OLD_BOOT_ID))
        self.wait = self.enterContext(patch.object(setup_reboot, "_wait_for_remote_restart", return_value=True))
        self.health = self.enterContext(patch("lib.sysadmin_health.run_health", return_value=0))
        self.proxmox_health = self.enterContext(patch.object(setup_reboot, "_verify_proxmox_restart", return_value=True))

    def test_dry_run_and_invalid_wait_do_not_probe_or_restart(self) -> None:
        self.assertEqual(setup_reboot.restart_after_setup(_config(dry_run=True), wait_for_restart=True), 0)
        for host in ("localhost", "127.0.0.1", "::1"):
            self.assertEqual(setup_reboot.restart_after_setup(_config(host=host), wait_for_restart=True), 1)
        self.status.assert_not_called()
        self.request.assert_not_called()

    def test_invalid_identity_does_not_probe(self) -> None:
        for options in ({"host": "-unsafe"}, {"username": "unsafe;user"}):
            with self.subTest(options=options):
                self.assertEqual(setup_reboot.restart_after_setup(_config(**options)), 1)
        self.status.assert_not_called()
        self.request.assert_not_called()

    def test_clear_unsupported_and_unknown_status_do_not_restart(self) -> None:
        for status, expected in (("clear", 0), ("unsupported", 0), (None, 1)):
            with self.subTest(status=status):
                self.status.return_value = status
                self.assertEqual(setup_reboot.restart_after_setup(_config(), wait_for_restart=True), expected)
        self.request.assert_not_called()
        self.boot.assert_not_called()
        self.wait.assert_not_called()
        self.health.assert_not_called()
        self.proxmox_health.assert_not_called()

    def test_request_without_wait_skips_boot_and_health_probes(self) -> None:
        config = _config()
        self.assertEqual(setup_reboot.restart_after_setup(config), 0)
        self.request.assert_called_once_with(config, restart_unit=RESTART_UNIT)
        self.boot.assert_not_called()
        self.wait.assert_not_called()
        self.health.assert_not_called()

    def test_wait_checks_new_boot_before_health_and_propagates_health_failure(self) -> None:
        order = MagicMock()
        for name, mock in (("boot", self.boot), ("request", self.request), ("wait", self.wait), ("health", self.health)):
            order.attach_mock(mock, name)
        self.health.return_value = 7
        config = _config(ssh_key="/keys/private")
        self.assertEqual(setup_reboot.restart_after_setup(config, wait_for_restart=True), 7)
        self.assertEqual([call[0] for call in order.mock_calls], ["boot", "request", "wait", "health"])
        self.wait.assert_called_once_with(config, OLD_BOOT_ID, restart_unit=RESTART_UNIT)
        self.health.assert_called_once_with(config.host, config.username, config.ssh_key)

    def test_boot_probe_failure_prevents_restart(self) -> None:
        self.boot.return_value = None
        self.assertEqual(setup_reboot.restart_after_setup(_config(), wait_for_restart=True), 1)
        self.request.assert_not_called()
        self.wait.assert_not_called()
        self.health.assert_not_called()

    def test_failed_request_or_wait_does_not_run_health(self) -> None:
        self.request.return_value = False
        self.assertEqual(setup_reboot.restart_after_setup(_config(), wait_for_restart=True), 1)
        self.wait.assert_not_called()
        self.request.return_value = True
        self.wait.return_value = False
        self.assertEqual(setup_reboot.restart_after_setup(_config(), wait_for_restart=True), 1)
        self.health.assert_not_called()

    def test_proxmox_safety_cannot_be_bypassed_with_another_profile(self) -> None:
        for status, profile in (("needed", "server_proxmox"), ("needed-proxmox", "custom_steps")):
            with self.subTest(status=status, profile=profile):
                self.status.return_value = status
                config = _config(system_type=profile)
                with patch.object(setup_reboot, "_prepare_proxmox_restart", return_value=False) as safety:
                    self.assertEqual(setup_reboot.restart_after_setup(config), 1)
                safety.assert_called_once_with(config)
        self.request.assert_not_called()

    def test_safe_proxmox_target_can_restart(self) -> None:
        self.status.return_value = "needed-proxmox"
        with patch.object(setup_reboot, "_prepare_proxmox_restart", return_value=True):
            self.assertEqual(setup_reboot.restart_after_setup(_config()), 0)
        self.request.assert_called_once()

    def test_proxmox_wait_allows_guest_shutdown_before_boot_wait(self) -> None:
        self.status.return_value = "needed-proxmox"
        config = _config()
        with patch.object(setup_reboot, "_prepare_proxmox_restart", return_value=True):
            self.assertEqual(setup_reboot.restart_after_setup(config, wait_for_restart=True), 0)
        self.request.assert_called_once_with(config, proxmox=True, restart_unit=RESTART_UNIT)
        self.wait.assert_called_once_with(config, OLD_BOOT_ID, timeout_seconds=2100, restart_unit=RESTART_UNIT)
        self.proxmox_health.assert_called_once_with(config)

    def test_proxmox_health_preserves_root_authentication_for_named_or_alternate_profiles(self) -> None:
        for status, profile in (("needed-proxmox", "server_proxmox"),
                                ("needed-proxmox", "custom_steps"), ("needed", "server_proxmox")):
            with self.subTest(status=status, profile=profile):
                self.status.return_value = status
                config = _config(username="developer", system_type=profile, ssh_key="/keys/private")
                with patch.object(setup_reboot, "_prepare_proxmox_restart", return_value=True):
                    self.assertEqual(setup_reboot.restart_after_setup(config, wait_for_restart=True), 0)
                self.health.assert_called_with(
                    config.host, "root", "/keys/private", control_path="/root/control.sock",
                )
                self.control.assert_called_with(config.host, "root", "/keys/private")
                self.proxmox_health.assert_called_with(config)

    def test_failed_proxmox_post_reboot_audit_fails_setup_result(self) -> None:
        self.status.return_value = "needed-proxmox"
        self.proxmox_health.return_value = False
        config = _config()
        with patch.object(setup_reboot, "_prepare_proxmox_restart", return_value=True):
            self.assertEqual(setup_reboot.restart_after_setup(config, wait_for_restart=True), 1)
        self.health.assert_called_once()
        self.proxmox_health.assert_called_once_with(config)

    def test_failed_boot_probe_does_not_schedule_proxmox_guest_shutdown(self) -> None:
        self.status.return_value = "needed-proxmox"
        self.boot.return_value = None
        with patch.object(setup_reboot, "_prepare_proxmox_restart") as prepare:
            self.assertEqual(setup_reboot.restart_after_setup(_config(), wait_for_restart=True), 1)
        prepare.assert_not_called()
        self.request.assert_not_called()


class ManagedVMRestartWorkflowTests(unittest.TestCase):
    def setUp(self) -> None:
        self.enterContext(patch.object(proxmox_vm_restart, "_drain_guest"))
        self.status = self.enterContext(patch.object(setup_reboot, "_restart_status", return_value="needed"))
        self.request = self.enterContext(patch.object(setup_reboot, "_request_restart", return_value=True))
        self.boot = self.enterContext(patch.object(setup_reboot, "_boot_id", return_value=OLD_BOOT_ID))
        self.wait = self.enterContext(patch.object(setup_reboot, "_wait_for_remote_restart", return_value=True))
        self.health = self.enterContext(patch("lib.sysadmin_health.run_health", return_value=0))
        self.proxmox_health = self.enterContext(patch.object(setup_reboot, "_verify_proxmox_restart"))
        self.pending = self.enterContext(patch.object(setup_reboot, "pending_vm_restart", return_value=107))
        self.provider_restart = self.enterContext(patch.object(setup_reboot, "request_vm_restart"))
        self.config = _config(host="192.0.2.41", machine_type="vm", hosted_node="pve.example.test")

    def test_pending_hardware_restarts_without_guest_marker_and_waits_for_guest_health(self) -> None:
        for status in ("clear", "needed"):
            with self.subTest(status=status):
                self.status.return_value = status
                order = MagicMock()
                for name, mock in (("boot", self.boot), ("provider", self.provider_restart),
                                   ("wait", self.wait), ("health", self.health)):
                    order.attach_mock(mock, name)
                self.assertEqual(setup_reboot.restart_after_setup(self.config, wait_for_restart=True), 0)
                self.assertEqual([call[0] for call in order.mock_calls], ["boot", "provider", "wait", "health"])
                self.provider_restart.assert_called_with(self.config, 107)
                self.wait.assert_called_with(self.config, OLD_BOOT_ID, restart_unit=None)
                self.health.assert_called_with(self.config.host, self.config.username, self.config.ssh_key)
        self.request.assert_not_called()
        self.proxmox_health.assert_not_called()

    def test_no_pending_hardware_retains_marker_behavior(self) -> None:
        self.pending.return_value = None
        self.status.return_value = "clear"
        self.assertEqual(setup_reboot.restart_after_setup(self.config), 0)
        self.request.assert_not_called()
        self.status.return_value = "needed"
        self.assertEqual(setup_reboot.restart_after_setup(self.config), 0)
        self.request.assert_called_once_with(self.config, restart_unit=ANY)
        self.provider_restart.assert_not_called()

    def test_failed_inspection_or_provider_restart_never_falls_back(self) -> None:
        for failure in (ValueError("ambiguous identity"), OSError("SSH failed"),
                        subprocess.TimeoutExpired("ssh", 30), RuntimeError("locked")):
            with self.subTest(failure=failure):
                self.pending.side_effect = failure
                self.assertEqual(setup_reboot.restart_after_setup(self.config), 1)
        self.provider_restart.assert_not_called()
        self.pending.side_effect = None
        self.provider_restart.side_effect = RuntimeError("shutdown timed out")
        self.assertEqual(setup_reboot.restart_after_setup(self.config, wait_for_restart=True), 1)
        self.wait.assert_not_called()
        self.health.assert_not_called()
        self.request.assert_not_called()

    def test_dry_run_and_non_managed_targets_skip_provider(self) -> None:
        self.assertEqual(setup_reboot.restart_after_setup(_config(
            machine_type="vm", hosted_node="pve.example.test", dry_run=True,
        )), 0)
        for config in (_config(machine_type="vm"), _config(machine_type="container", hosted_node="pve.example.test")):
            self.assertEqual(setup_reboot.restart_after_setup(config), 0)
        self.pending.assert_not_called()
        self.provider_restart.assert_not_called()

    def test_failed_boot_read_prevents_hardware_restart(self) -> None:
        self.boot.return_value = None
        self.assertEqual(setup_reboot.restart_after_setup(self.config, wait_for_restart=True), 1)
        self.provider_restart.assert_not_called()

    def test_provider_restart_without_wait_skips_guest_checks(self) -> None:
        self.status.return_value = "clear"
        self.assertEqual(setup_reboot.restart_after_setup(self.config), 0)
        self.provider_restart.assert_called_once_with(self.config, 107)
        self.boot.assert_not_called()
        self.wait.assert_not_called()
        self.health.assert_not_called()

    def test_real_provider_inspection_and_restart_path_uses_api_pending_fields(self) -> None:
        self.pending.side_effect = proxmox_vm_restart.pending_vm_restart
        self.provider_restart.side_effect = proxmox_vm_restart.request_vm_restart
        self.status.return_value = "clear"
        results = [
            _result(json.dumps([{"vmid": 107, "name": "vm-192-0-2-41", "status": "running"},
                                {"vmid": 108, "status": "running"}])),
            _result('{"ipconfig0":"ip=192.0.2.41/24"}'),
            _result('[{"key":"memory","value":"4096","pending":"8192"}]'),
            _result(),
        ]
        with patch.object(proxmox_vm_restart, "run", side_effect=results) as run:
            self.assertEqual(setup_reboot.restart_after_setup(self.config), 0)
        self.assertEqual([call.args[0][-1] for call in run.call_args_list], [
            "pvesh get /nodes/localhost/qemu --output-format json",
            "pvesh get /nodes/localhost/qemu/107/config --output-format json",
            "pvesh get /nodes/localhost/qemu/107/pending --output-format json",
            "qm reboot 107 --timeout 180",
        ])
        self.request.assert_not_called()

    def test_bad_api_json_stops_before_any_restart(self) -> None:
        self.pending.side_effect = proxmox_vm_restart.pending_vm_restart
        with patch.object(proxmox_vm_restart, "run", return_value=_result("invalid JSON")):
            self.assertEqual(setup_reboot.restart_after_setup(self.config), 1)
        self.request.assert_not_called()
        self.provider_restart.assert_not_called()


class ProxmoxVMPendingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.real_drain = proxmox_vm_restart._drain_guest
        self.drain = self.enterContext(patch.object(proxmox_vm_restart, "_drain_guest"))
        self.config = _config(host="192.0.2.41", machine_type="vm", hosted_node="pve.example.test",
                              friendly_name="test-vm", hosted_user="operator", hosted_key="/keys/provider")
        self.guest = {"vmid": 107, "name": "test-vm", "status": "running"}
        self.observed = {"ipconfig0": "ip=192.0.2.41/24,gw=192.0.2.1"}
        self.api = self.enterContext(patch.object(proxmox_vm_restart, "_api"))

    def inspect(self, rows):
        self.api.side_effect = [[self.guest], self.observed, rows]
        return proxmox_vm_restart.pending_vm_restart(self.config)

    def test_current_values_do_not_trigger_restart_but_pending_zero_and_deletion_do(self) -> None:
        for rows, expected in (([], None), ([{"key": "memory", "value": 8192}], None),
                               ([{"key": "memory", "value": 4096, "pending": 8192}], 107),
                               ([{"key": "balloon", "pending": 0}], 107),
                               ([{"key": "hostpci0", "value": "device", "delete": 1}], 107),
                               ([{"key": "hostpci0", "value": "device", "delete": 2}], 107)):
            with self.subTest(rows=rows):
                self.assertEqual(self.inspect(rows), expected)
        self.assertEqual(self.api.call_args.args[1], "/nodes/localhost/qemu/107/pending")

    def test_bad_pending_payloads_fail_closed(self) -> None:
        for rows in ({}, None, [None], [{}], [{"key": "memory"}],
                     [{"key": "memory", "delete": "0", "value": 4096}],
                     [{"key": "memory", "pending": None}], [{"key": "memory", "pending": {}}],
                     [{"key": "unsafe\n", "pending": 8192}]):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                self.inspect(rows)

    def test_missing_duplicate_and_mismatched_identity_is_rejected(self) -> None:
        for guests in ([], [self.guest, self.guest], [{**self.guest, "name": "another-vm"}],
                       [{**self.guest, "vmid": "107"}], [{**self.guest, "vmid": 99}], [None]):
            self.api.side_effect = [guests]
            with self.subTest(guests=guests), self.assertRaises(ValueError):
                proxmox_vm_restart.pending_vm_restart(self.config)
        self.observed = {"ipconfig0": "ip=192.0.2.42/24"}
        with self.assertRaisesRegex(ValueError, "setup address"):
            self.inspect([])

    def test_hostname_override_and_secondary_ipconfig_are_supported(self) -> None:
        self.config.system_hostname = "renamed-vm"
        self.guest["name"] = "renamed-vm"
        self.observed = {"ipconfig0": "ip=dhcp", "ipconfig1": "ip=192.0.2.41/24"}
        self.assertEqual(self.inspect([{"key": "cores", "pending": 4}]), 107)

    def test_locked_or_stopped_vm_is_rejected(self) -> None:
        for guest, observed in (({**self.guest, "status": "stopped"}, self.observed),
                                ({**self.guest, "lock": "backup"}, self.observed),
                                (self.guest, {**self.observed, "lock": "snapshot"})):
            self.api.side_effect = [[guest], observed, [{"key": "memory", "pending": 8192}]]
            with self.subTest(guest=guest, observed=observed), self.assertRaises(ValueError):
                proxmox_vm_restart.pending_vm_restart(self.config)

    def test_provider_request_preserves_separate_credentials_and_bounded_graceful_reboot(self) -> None:
        with (
            patch.object(proxmox_vm_restart, "run", return_value=_result()) as run,
            patch.object(proxmox_vm_restart, "get_ssh_control_path", return_value="/provider/control") as control,
            patch("lib.ssh_utils.get_workspace_known_hosts_path", return_value="/workspace/known_hosts"),
        ):
            proxmox_vm_restart.request_vm_restart(self.config, 107)
        command = run.call_args.args[0]
        self.assertIn("StrictHostKeyChecking=yes", command)
        self.assertIn("UserKnownHostsFile=/workspace/known_hosts", command)
        self.assertIn("/keys/provider", command)
        self.assertEqual(command[-2:], ["operator@pve.example.test", "qm reboot 107 --timeout 180"])
        self.assertEqual(run.call_args.kwargs["timeout"], 240)
        control.assert_called_once_with("pve.example.test", "operator", "/keys/provider")

    def test_invalid_provider_inputs_and_command_failures_do_not_succeed(self) -> None:
        with patch.object(proxmox_vm_restart, "run", return_value=_result()) as run:
            for field, value in (("hosted_node", "-unsafe"), ("hosted_user", "unsafe;user")):
                original = getattr(self.config, field)
                setattr(self.config, field, value)
                with self.subTest(field=field), self.assertRaises(ValueError):
                    proxmox_vm_restart.request_vm_restart(self.config, 107)
                setattr(self.config, field, original)
            with self.assertRaises(ValueError):
                proxmox_vm_restart.request_vm_restart(self.config, True)
            run.assert_not_called()
            self.drain.assert_not_called()
            run.return_value = _result(returncode=1)
            with self.assertRaises(RuntimeError):
                proxmox_vm_restart.request_vm_restart(self.config, 107)

    def test_busy_guest_prevents_provider_restart(self) -> None:
        self.drain.side_effect = RuntimeError("build is active")
        with patch.object(proxmox_vm_restart, "_provider_command") as power:
            with self.assertRaisesRegex(RuntimeError, "build is active"):
                proxmox_vm_restart.request_vm_restart(self.config, 107)
        power.assert_not_called()

    def test_guest_drain_uses_guest_identity_and_isolated_root_helper(self) -> None:
        self.config.ssh_key = "/keys/guest"
        with patch.object(proxmox_vm_restart, "run", return_value=_result()) as run, \
             patch.object(proxmox_vm_restart, "get_ssh_control_path", return_value="/guest/control") as control, \
             patch("lib.ssh_utils.get_workspace_known_hosts_path", return_value="/workspace/known_hosts"):
            self.real_drain(self.config)
            command = run.call_args.args[0]
            self.assertIn("/keys/guest", command)
            self.assertEqual(command[-2], "root@192.0.2.41")
            self.assertEqual(shlex.split(command[-1])[:3], ["/usr/bin/python3", "-I", "-c"])
            self.assertIn("_prepare_local_vm_power()", command[-1])
            control.assert_called_once_with(self.config.host, "root", "/keys/guest")
            run.return_value = _result(returncode=1)
            with self.assertRaisesRegex(RuntimeError, "Guest power preparation"):
                self.real_drain(self.config)


class RestartTransportTests(unittest.TestCase):
    def test_boot_probe_rejects_banners_and_malformed_values(self) -> None:
        for output in ("", "banner", OLD_BOOT_ID.replace("-", ""), f"banner\n{OLD_BOOT_ID}"):
            with self.subTest(output=output), patch.object(setup_reboot, "_ssh_result", return_value=_result(output)):
                self.assertIsNone(setup_reboot._boot_id(_config()))
        with patch.object(setup_reboot, "_ssh_result", return_value=_result(OLD_BOOT_ID.upper() + "\n")):
            self.assertEqual(setup_reboot._boot_id(_config()), OLD_BOOT_ID)

    def test_wait_tolerates_disconnects_and_ignores_invalid_or_unchanged_boot_ids(self) -> None:
        results = (
            subprocess.TimeoutExpired("ssh", 20), _result(returncode=255),
            _result(OLD_BOOT_ID), _result("varying SSH banner"), _result(NEW_BOOT_ID),
        )
        with (
            patch.object(setup_reboot, "_ssh_result", side_effect=results) as ssh,
            patch.object(setup_reboot.time, "monotonic", return_value=0),
            patch.object(setup_reboot.time, "sleep") as sleep,
        ):
            self.assertTrue(setup_reboot._wait_for_remote_restart(_config(), OLD_BOOT_ID))
        self.assertEqual(ssh.call_count, len(results))
        self.assertEqual(sleep.call_count, len(results) - 1)

    def test_wait_deadline_bounds_probes_and_reports_failure(self) -> None:
        with (
            patch.object(setup_reboot, "_RESTART_WAIT_SECONDS", 10),
            patch.object(setup_reboot.time, "monotonic", side_effect=(0, 9, 10, 10)),
            patch.object(setup_reboot.time, "sleep"),
            patch.object(setup_reboot, "_ssh_result", return_value=_result("invalid")) as ssh,
        ):
            self.assertFalse(setup_reboot._wait_for_remote_restart(_config(), OLD_BOOT_ID))
        self.assertEqual(ssh.call_args.kwargs["timeout"], 1)

    def test_failed_restart_job_stops_waiting_before_restart_timeout(self) -> None:
        output = io.StringIO()
        with (
            patch.object(setup_reboot, "_ssh_result", side_effect=[
                _result(OLD_BOOT_ID),
                _result("ActiveState=failed\nResult=exit-code\nExecMainStatus=1\n"),
                _result("Error: refusing explicit host restart: reboot refused\n"),
            ]) as ssh,
            patch.object(setup_reboot.time, "monotonic", return_value=0),
            patch.object(setup_reboot.time, "sleep") as sleep,
            redirect_stdout(output),
        ):
            self.assertFalse(setup_reboot._wait_for_remote_restart(
                _config(), OLD_BOOT_ID, timeout_seconds=2100, restart_unit=RESTART_UNIT,
            ))
        sleep.assert_not_called()
        self.assertEqual(ssh.call_count, 3)
        self.assertIn(RESTART_UNIT + ".service", ssh.call_args.args[1])
        self.assertIn("exit-code, exit 1", output.getvalue())
        self.assertIn("Error: refusing explicit host restart: reboot refused", output.getvalue())
        self.assertIn("journalctl -u " + RESTART_UNIT, output.getvalue())

    def test_failed_restart_stays_failed_when_journal_cannot_be_read(self) -> None:
        for journal in (_result(returncode=255), OSError("SSH unavailable"),
                        subprocess.TimeoutExpired("ssh", 10)):
            with (
                self.subTest(journal=journal),
                patch.object(setup_reboot, "_ssh_result", side_effect=[
                    _result("ActiveState=failed\nResult=exit-code\nExecMainStatus=1\n"), journal,
                ]),
                redirect_stdout(io.StringIO()) as output,
            ):
                self.assertTrue(setup_reboot._restart_job_failed(_config(), RESTART_UNIT, timeout=10))
            self.assertIn("exit-code, exit 1", output.getvalue())
            self.assertIn("journalctl -u " + RESTART_UNIT, output.getvalue())

    def test_restart_journal_uses_remaining_wait_budget(self) -> None:
        for elapsed in (4, 5):
            with (
                self.subTest(elapsed=elapsed),
                patch.object(setup_reboot.time, "monotonic", side_effect=(0, elapsed)),
                patch.object(setup_reboot, "_ssh_result", side_effect=[
                    _result("ActiveState=failed\n"), _result("restart refused"),
                ]) as ssh,
            ):
                self.assertTrue(setup_reboot._restart_job_failed(_config(), RESTART_UNIT, timeout=5))
            if elapsed == 4:
                self.assertEqual(ssh.call_args.kwargs["timeout"], 1)
                self.assertIn("--lines=20", ssh.call_args.args[1])
            else:
                ssh.assert_called_once()

    def test_wait_tolerates_running_job_or_probe_disconnect_and_then_new_boot(self) -> None:
        for job in (_result("ActiveState=active\nResult=success\n"), _result(returncode=255),
                    subprocess.TimeoutExpired("ssh", 10)):
            with (
                self.subTest(job=job),
                patch.object(setup_reboot, "_ssh_result", side_effect=[_result(OLD_BOOT_ID), job, _result(NEW_BOOT_ID)]) as ssh,
                patch.object(setup_reboot.time, "monotonic", return_value=0),
                patch.object(setup_reboot.time, "sleep"),
            ):
                self.assertTrue(setup_reboot._wait_for_remote_restart(
                    _config(), OLD_BOOT_ID, restart_unit=RESTART_UNIT,
                ))
                self.assertEqual(ssh.call_count, 3)

    def test_new_boot_never_inspects_unit_from_the_previous_boot(self) -> None:
        with (
            patch.object(setup_reboot, "_ssh_result", return_value=_result(NEW_BOOT_ID)) as ssh,
            patch.object(setup_reboot.time, "monotonic", return_value=0),
        ):
            self.assertTrue(setup_reboot._wait_for_remote_restart(
                _config(), OLD_BOOT_ID, restart_unit=RESTART_UNIT,
            ))
        ssh.assert_called_once()

    def test_restart_job_probe_uses_remaining_wait_budget(self) -> None:
        with patch.object(setup_reboot, "_ssh_result", return_value=_result("ActiveState=active")) as ssh:
            self.assertFalse(setup_reboot._restart_job_failed(_config(), RESTART_UNIT, timeout=1))
        self.assertEqual(ssh.call_args.kwargs["timeout"], 1)

    def test_restart_job_name_is_validated_before_scheduling(self) -> None:
        with patch.object(setup_reboot, "_ssh_result") as ssh:
            with self.assertRaisesRegex(ValueError, "Invalid setup restart unit"):
                setup_reboot._request_restart(_config(), restart_unit="--invalid")
        ssh.assert_not_called()

    def test_restart_uses_delayed_systemd_request_and_reports_transport_failures(self) -> None:
        for host in ("localhost", "example.test"):
            with (
                self.subTest(host=host),
                patch.object(setup_reboot, "run", return_value=_result()) as local,
                patch.object(setup_reboot, "_ssh_result", return_value=_result()) as remote,
            ):
                self.assertTrue(setup_reboot._request_restart(_config(host=host)))
                command = local.call_args.args[0] if host == "localhost" else shlex.split(remote.call_args.args[1])
                self.assertIn("--on-active=2s", command)
                self.assertEqual(command[-4:-1], ["/usr/bin/python3", "-I", "-c"])
                self.assertIn("_restart_local_host()", command[-1])
        with patch.object(setup_reboot, "_ssh_result", return_value=_result(returncode=255)):
            self.assertFalse(setup_reboot._request_restart(_config()))
        with patch.object(setup_reboot, "_ssh_result", side_effect=OSError("SSH unavailable")):
            self.assertFalse(setup_reboot._request_restart(_config()))

    def test_proxmox_preflight_allows_running_guests_but_rejects_errors_and_locks(self) -> None:
        config = _config(system_type="server_proxmox")
        report = ProxmoxMaintenanceReport(config.host, config.host)
        with patch("lib.proxmox.maintenance.collect_maintenance_report", return_value=report):
            self.assertTrue(setup_reboot._prepare_proxmox_restart(config))
            report.errors.append("active tasks")
            self.assertFalse(setup_reboot._prepare_proxmox_restart(config))
            report.errors.clear()
            report.running_guests.append(MagicMock(vmid=101))
            self.assertTrue(setup_reboot._prepare_proxmox_restart(config))
            report.running_guests.clear()
            report.locked_guests.append(MagicMock(vmid=102))
            self.assertFalse(setup_reboot._prepare_proxmox_restart(config))
        with patch("lib.proxmox.maintenance.collect_maintenance_report", side_effect=OSError("inspection failed")):
            self.assertFalse(setup_reboot._prepare_proxmox_restart(config))
        with (
            patch("lib.proxmox.maintenance.collect_maintenance_report") as collect,
            patch("lib.proxmox.maintenance.collect_local_maintenance_report", return_value=ProxmoxMaintenanceReport("pve1", "localhost")),
        ):
            self.assertTrue(setup_reboot._prepare_proxmox_restart(_config(host="localhost")))
            collect.assert_not_called()

    def test_proxmox_restart_runs_independently_on_target(self) -> None:
        with patch.object(setup_reboot, "_ssh_result", return_value=_result()) as remote:
            self.assertTrue(setup_reboot._request_restart(_config(), proxmox=True))
        command = shlex.split(remote.call_args.args[1])
        self.assertIn("--on-active=2s", command)
        self.assertIn("--property=RuntimeMaxSec=2400", command)
        self.assertEqual(command[-3:-1], ["/usr/bin/python3", "-c"])
        self.assertIn("_restart_local_proxmox()", command[-1])

    def test_preflight_reports_inactive_storage_warning_for_local_and_remote_targets(self) -> None:
        warning = "Storage archive32 is inactive"
        for host in ("localhost", "192.168.0.23"):
            with (
                self.subTest(host=host),
                patch("lib.proxmox.maintenance.collect_maintenance_report") as remote,
                patch("lib.proxmox.maintenance.collect_local_maintenance_report") as local,
                redirect_stdout(io.StringIO()) as output,
            ):
                audit = local if host == "localhost" else remote
                audit.return_value = ProxmoxMaintenanceReport(host, host, warnings=[warning])
                self.assertTrue(setup_reboot._prepare_proxmox_restart(_config(host=host)))
                self.assertTrue(audit.call_args.kwargs["allow_inactive_storage"])
                self.assertIn(warning, output.getvalue())


class ProxmoxGuestShutdownTests(unittest.TestCase):
    TASK = "UPID:pve1:00000001:00000002:00000003:stopall::root@pam:"

    def setUp(self) -> None:
        self.run = self.enterContext(patch.object(setup_reboot, "run"))
        self.sleep = self.enterContext(patch.object(setup_reboot.time, "sleep"))
        self.enterContext(patch.object(setup_reboot.time, "monotonic", return_value=0))

    def test_graceful_shutdown_waits_for_native_ordered_task(self) -> None:
        self.run.side_effect = [
            _result(json.dumps(self.TASK)), _result('{"status":"running"}'),
            _result('{"status":"stopped","exitstatus":"OK"}'),
        ]
        self.assertTrue(setup_reboot._shutdown_proxmox_guests())
        self.assertEqual(self.run.call_args_list[0].args[0], [
            "pvesh", "create", "/nodes/localhost/stopall", "--force-stop", "0",
            "--timeout", "180", "--output-format", "json",
        ])
        self.assertEqual(self.run.call_args_list[1].args[0], [
            "pvenode", "task", "status", self.TASK, "--output-format", "json",
        ])
        self.sleep.assert_called_once()

    def test_cli_progress_before_final_json_does_not_block_host_reboot(self) -> None:
        output = f"Stopping CT 107\nall VMs and CTs stopped\n{json.dumps(self.TASK)}\n"
        self.run.side_effect = [_result(output), _result('{"status":"stopped","exitstatus":"OK"}')]
        self.assertTrue(setup_reboot._shutdown_proxmox_guests())
        self.assertEqual(self.run.call_args_list[0].kwargs["timeout"], 1800)
        self.sleep.assert_not_called()

    def test_synchronous_shutdown_consumes_the_shared_status_deadline(self) -> None:
        self.run.side_effect = [_result(json.dumps(self.TASK)), _result('{"status":"running"}')]
        with patch.object(setup_reboot.time, "monotonic", side_effect=(0, 1799, 1800, 1800)):
            self.assertFalse(setup_reboot._shutdown_proxmox_guests())
        self.assertEqual(self.run.call_args.kwargs["timeout"], 1)

    def test_bad_shutdown_task_response_fails_closed(self) -> None:
        for response in ("", "[]", "null", '"invalid"', json.dumps(self.TASK.replace("stopall", "startall")),
                         "all VMs and CTs stopped\n", f'{json.dumps(self.TASK)}\nunexpected trailing output'):
            with self.subTest(response=response):
                self.run.return_value = _result(response)
                self.assertFalse(setup_reboot._shutdown_proxmox_guests())

    def test_missing_failed_and_invalid_task_status_do_not_succeed(self) -> None:
        for status in ("", "[]", "null", '{"status":"unknown"}', '{"status":"stopped"}',
                       '{"status":"stopped","exitstatus":"shutdown timed out"}'):
            with self.subTest(status=status):
                self.run.side_effect = [_result(json.dumps(self.TASK)), _result(status)]
                self.assertFalse(setup_reboot._shutdown_proxmox_guests())

    def test_transport_failure_or_timeout_aborts_shutdown_wait(self) -> None:
        for failure in (_result(returncode=1), OSError("cannot run"), subprocess.TimeoutExpired("pvesh", 30)):
            with self.subTest(failure=failure):
                self.run.side_effect = [failure]
                self.assertFalse(setup_reboot._shutdown_proxmox_guests())
        self.sleep.assert_not_called()

    def test_shutdown_deadline_bounds_status_queries(self) -> None:
        self.run.side_effect = [_result(json.dumps(self.TASK)), _result('{"status":"running"}')]
        with (
            patch.object(setup_reboot, "_GUEST_SHUTDOWN_WAIT_SECONDS", 5),
            patch.object(setup_reboot.time, "monotonic", side_effect=(0, 4, 5, 5)),
        ):
            self.assertFalse(setup_reboot._shutdown_proxmox_guests())
        self.assertEqual(self.run.call_args.kwargs["timeout"], 1)


class TargetRestartLockTests(unittest.TestCase):
    def test_host_and_proxmox_restart_wait_for_final_setup_completion(self) -> None:
        for restart in (setup_reboot._restart_local_host, setup_reboot._restart_local_proxmox):
            with (
                self.subTest(restart=restart.__name__),
                tempfile.TemporaryDirectory() as root,
                patch.object(scheduled, "SETUP_LOCK_FILE", str(Path(root) / "setup.lock")),
                patch.object(setup_reboot.os, "geteuid", return_value=0),
                patch.object(scheduled.os, "fstat", return_value=MagicMock(st_mode=0o100600, st_uid=0)),
                patch("lib.builds.coordinator.LOCK", str(Path(root) / "no-coordinator")),
                patch.object(setup_reboot, "can_restart_system", return_value=True),
                patch.object(setup_reboot, "_local_restart_status", return_value="needed-proxmox"),
                patch("lib.proxmox.preflight.check_proxmox_update_safety",
                      return_value=ProxmoxMaintenanceReport("pve1", "localhost")),
                patch.object(setup_reboot, "retain_reboot_drain") as drain,
                patch.object(setup_reboot, "run", return_value=_result()) as reboot,
                patch.object(scheduled.time, "monotonic", return_value=0),
                open(Path(root) / "setup.lock", "a+") as completion,
            ):
                fcntl.flock(completion, fcntl.LOCK_EX | fcntl.LOCK_NB)

                def finish_completion(_delay):
                    reboot.assert_not_called()
                    drain.assert_not_called()
                    fcntl.flock(completion, fcntl.LOCK_UN)

                with patch.object(scheduled.time, "sleep", side_effect=finish_completion) as wait:
                    self.assertEqual(restart(), 0)
                wait.assert_called_once()
                drain.assert_called_once_with()
                self.assertEqual(reboot.call_args.args[0], ["/usr/bin/systemctl", "reboot", "--no-wall"])


class ProxmoxTargetRestartTests(unittest.TestCase):
    def setUp(self) -> None:
        self.lock = self.enterContext(patch.object(setup_reboot, "maintenance_lock", side_effect=lambda **kwargs: nullcontext(True)))
        self.status = self.enterContext(patch.object(setup_reboot, "_local_restart_status", return_value="needed-proxmox"))
        self.collect = self.enterContext(patch("lib.proxmox.preflight.check_proxmox_update_safety"))
        self.shutdown = self.enterContext(patch.object(setup_reboot, "_shutdown_proxmox_guests", return_value=True))
        self.reboot = self.enterContext(patch.object(setup_reboot, "run", return_value=_result()))
        self.running = ProxmoxMaintenanceReport("pve1", "localhost", running_guests=[MagicMock(vmid=107)])
        self.stopped = ProxmoxMaintenanceReport("pve1", "localhost")

    def test_shutdown_and_verification_precede_reboot_under_lock(self) -> None:
        held = []

        @contextmanager
        def lock(*, wait_seconds):
            self.assertEqual(wait_seconds, 60)
            held.append(True)
            try:
                yield True
            finally:
                held.pop()

        self.lock.side_effect = lock
        self.collect.side_effect = [self.running, self.stopped]
        self.shutdown.side_effect = lambda: bool(held)
        self.reboot.side_effect = lambda *args, **kwargs: _result() if held else self.fail("lock not held")
        self.assertEqual(setup_reboot._restart_local_proxmox(), 0)
        self.shutdown.assert_called_once_with()
        self.assertEqual(self.collect.call_count, 2)
        self.assertEqual(self.collect.call_args.kwargs, {
            "require_evacuated": True, "allow_inactive_storage": True,
        })
        self.assertEqual(self.reboot.call_args.args[0], ["/usr/bin/systemctl", "reboot", "--no-wall"])

    def test_share_lost_after_container_shutdown_does_not_block_reboot(self) -> None:
        self.stopped.storage_states = {"local": "active", "archive_01_write": "inactive"}
        self.stopped.warnings = [
            "Storage archive_01_write is inactive; "
            "explicit restart can proceed, but dependent guests and jobs "
            "may be unavailable until storage returns",
        ]
        self.collect.side_effect = [self.running, self.stopped]
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(setup_reboot._restart_local_proxmox(), 0)
        self.assertTrue(all(call.kwargs["allow_inactive_storage"] for call in self.collect.call_args_list))
        self.assertIn("until storage returns", output.getvalue())
        self.shutdown.assert_called_once()
        self.reboot.assert_called_once()

    def test_busy_lock_or_cleared_marker_never_stops_guests(self) -> None:
        self.lock.side_effect = lambda **kwargs: nullcontext(False)
        self.assertEqual(setup_reboot._restart_local_proxmox(), 1)
        self.lock.side_effect = lambda **kwargs: nullcontext(True)
        self.status.return_value = "clear"
        self.assertEqual(setup_reboot._restart_local_proxmox(), 0)
        self.shutdown.assert_not_called()
        self.collect.assert_not_called()
        self.reboot.assert_not_called()

    def test_preexisting_errors_or_locks_block_guest_shutdown(self) -> None:
        for report in (
            ProxmoxMaintenanceReport("pve1", "localhost", errors=["active backup"]),
            ProxmoxMaintenanceReport("pve1", "localhost", locked_guests=[MagicMock(vmid=107)]),
        ):
            with self.subTest(report=report):
                self.collect.side_effect = RuntimeError("; ".join(report.reboot_blockers()))
                self.assertEqual(setup_reboot._restart_local_proxmox(), 1)
        self.shutdown.assert_not_called()
        self.reboot.assert_not_called()

    def test_shutdown_failure_remaining_guests_or_new_health_error_block_reboot(self) -> None:
        self.collect.return_value = self.running
        self.shutdown.return_value = False
        self.assertEqual(setup_reboot._restart_local_proxmox(), 1)
        self.shutdown.return_value = True
        for final in (
            self.running,
            ProxmoxMaintenanceReport("pve1", "localhost", errors=["lost quorum"]),
            ProxmoxMaintenanceReport("pve1", "localhost", locked_guests=[MagicMock(vmid=107)]),
        ):
            with self.subTest(final=final):
                self.collect.side_effect = [self.running, RuntimeError("; ".join(final.reboot_blockers()))]
                self.assertEqual(setup_reboot._restart_local_proxmox(), 1)
        self.reboot.assert_not_called()

    def test_operator_managed_topologies_and_package_state_block_before_shutdown(self) -> None:
        for reason in (
            "HA resources require operator-managed Proxmox maintenance",
            "Ceph requires operator-managed Proxmox maintenance",
            "dpkg reports an incomplete package transaction",
            "Held Proxmox packages require review",
        ):
            with self.subTest(reason=reason):
                self.collect.side_effect = RuntimeError(reason)
                self.assertEqual(setup_reboot._restart_local_proxmox(), 1)
        self.shutdown.assert_not_called()
        self.reboot.assert_not_called()

    def test_target_no_longer_capable_of_proxmox_reboot_never_stops_guests(self) -> None:
        for status in ("unsupported", "needed"):
            with self.subTest(status=status):
                self.status.return_value = status
                self.assertEqual(setup_reboot._restart_local_proxmox(), 1)
        self.collect.assert_not_called()
        self.shutdown.assert_not_called()
        self.reboot.assert_not_called()

    def test_failed_host_reboot_request_returns_failure(self) -> None:
        self.collect.return_value = self.stopped
        for failure in (_result(returncode=1), OSError("cannot reboot"), subprocess.TimeoutExpired("systemctl", 30)):
            with self.subTest(failure=failure):
                self.reboot.side_effect = [failure]
                self.assertEqual(setup_reboot._restart_local_proxmox(), 1)

    def test_already_evacuated_node_reboots_without_stopall(self) -> None:
        self.stopped.storage_states = {"archive32": "inactive"}
        self.stopped.warnings = ["Storage archive32 is inactive"]
        self.collect.return_value = self.stopped
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(setup_reboot._restart_local_proxmox(), 0)
        self.assertIn("WARNING: Storage archive32 is inactive", output.getvalue())
        self.collect.assert_called_once_with(allow_inactive_storage=True)
        self.shutdown.assert_not_called()
        self.reboot.assert_called_once()


class ProxmoxRestartVerificationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.collect = self.enterContext(patch("lib.proxmox.maintenance.collect_maintenance_report"))
        self.remote = self.enterContext(patch.object(setup_reboot, "_ssh_result", return_value=_result()))
        self.sleep = self.enterContext(patch.object(setup_reboot.time, "sleep"))
        self.enterContext(patch.object(setup_reboot.time, "monotonic", return_value=0))
        self.healthy = ProxmoxMaintenanceReport("pve1", "example.test", running_guests=[MagicMock(vmid=107)])

    def test_readiness_wait_accepts_autostart_guests_and_recovers_from_boot_failures(self) -> None:
        self.collect.side_effect = [
            OSError("SSH reconnecting"),
            ProxmoxMaintenanceReport("pve1", "example.test", errors=["pveproxy activating"]),
            self.healthy,
        ]
        self.assertTrue(setup_reboot._verify_proxmox_restart(_config()))
        self.assertEqual(self.collect.call_count, 3)
        self.assertEqual(self.sleep.call_count, 2)
        self.remote.assert_not_called()

    def test_post_reboot_failure_is_bounded_and_does_not_claim_success(self) -> None:
        self.collect.return_value = ProxmoxMaintenanceReport("pve1", "example.test", errors=["Core service pveproxy is failed"])
        output = io.StringIO()
        with (
            patch.object(setup_reboot, "_RESTART_WAIT_SECONDS", 5),
            patch.object(setup_reboot.time, "monotonic", side_effect=(0, 4, 5, 5)),
            redirect_stdout(output),
        ):
            self.assertFalse(setup_reboot._verify_proxmox_restart(_config()))
        self.assertIn("unhealthy after restart", output.getvalue())
        self.assertIn("Core service pveproxy is failed", output.getvalue())

    def test_post_reboot_ghost_storage_remains_visible_without_failing_host_readiness(self) -> None:
        self.healthy.storage_states = {"local": "active", "archive32": "inactive"}
        self.healthy.warnings = ["Storage archive32 is inactive"]
        self.collect.return_value = self.healthy
        with redirect_stdout(io.StringIO()) as output:
            self.assertTrue(setup_reboot._verify_proxmox_restart(_config()))
        self.assertIn("archive32=inactive", output.getvalue())
        self.assertIn("WARNING: Storage archive32 is inactive", output.getvalue())
        self.assertTrue(self.collect.call_args.kwargs["allow_inactive_storage"])

    def test_audit_commands_share_remaining_deadline_and_saved_root_identity(self) -> None:
        def audit(host, *, command_runner, allow_inactive_storage):
            self.assertTrue(allow_inactive_storage)
            self.assertEqual((host.address, host.user, host.ssh_key), ("example.test", "root", "/keys/private"))
            command_runner(host, "systemctl is-active pveproxy")
            with self.assertRaises(TimeoutError):
                command_runner(host, "late command")
            return self.healthy

        self.collect.side_effect = audit
        config = _config(ssh_key="/keys/private")
        with (
            patch.object(setup_reboot, "_RESTART_WAIT_SECONDS", 5),
            patch.object(setup_reboot.time, "monotonic", side_effect=(0, 0, 4, 5)),
        ):
            self.assertTrue(setup_reboot._verify_proxmox_restart(config))
        self.remote.assert_called_once_with(config, "systemctl is-active pveproxy", timeout=1)


class RestartCliTests(unittest.TestCase):
    def test_invalid_wait_flags_fail_before_setup_side_effects(self) -> None:
        parser, _, _ = basaltwater.create_basaltwater_parser()
        for flags in (
            ["server_web", "example.test", "--wait-for-restart"],
            ["server_web", "localhost", "--restart-if-needed", "--wait-for-restart"],
        ):
            with (
                self.subTest(flags=flags),
                patch.object(basaltwater, "run_remote_setup") as setup,
                patch.object(basaltwater, "prompt_for_missing_passwords") as passwords,
                patch.object(basaltwater, "restart_after_setup") as restart,
            ):
                self.assertEqual(basaltwater.run_setup_command(parser.parse_args(["setup", *flags])), 1)
                setup.assert_not_called()
                passwords.assert_not_called()
                restart.assert_not_called()


if __name__ == "__main__":
    unittest.main()

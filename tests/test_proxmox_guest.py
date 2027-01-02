"""Tests for shared Proxmox guest helpers."""

from __future__ import annotations

from contextlib import redirect_stdout
import io
import ipaddress
import json
import os
import shlex
import subprocess
import sys
import tempfile
from threading import Barrier
import unittest
from unittest.mock import ANY, MagicMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from lib.proxmox.guest import (
    _build_guest_hostname,
    _CHECK_GUEST_ADDRESS,
    _PROBE_PROXMOX_HOST_SCRIPT,
    _create_with_vmid_retry,
    _get_next_vmid,
    _get_guest_gateway,
    _get_host_nameservers,
    _guest_ssh_reachable_from_controller,
    _parse_corosync_config,
    _resolve_storage_pool,
    _storage_pool_supports_content,
    ProvisionError,
    enroll_provisioned_guest_host_keys,
    ensure_guest_ipv4_route,
    _ssh_run,
    _wait_for_guest_ssh,
    probe_proxmox_cluster,
    probe_proxmox_host,
    proxmox_storage_content_cache,
    read_guest_public_key,
    refresh_managed_guest_host_keys,
    remote_proxmox_locks,
    require_unused_guest_address,
    resolve_guest_ssh_key,
    guest_provisioning_locks,
)


class TestBuildGuestHostname(unittest.TestCase):
    def test_friendly_name_passthrough(self) -> None:
        self.assertEqual(
            _build_guest_hostname("10.0.0.50", "My Web Server", default_prefix="vm"),
            "my-web-server",
        )

    def test_default_prefix_rewrites_legacy_lxc_prefix(self) -> None:
        self.assertEqual(
            _build_guest_hostname("10.0.0.50", None, default_prefix="vm"),
            "vm-10-0-0-50",
        )
        self.assertEqual(
            _build_guest_hostname("10.0.0.50", None),
            "guest-10-0-0-50",
        )


class TestProvisioningConcurrency(unittest.TestCase):
    @patch("lib.proxmox.guest._ssh_run")
    def test_next_vmid_requires_success_and_a_valid_id(self, run):
        for rc, output in ((255, "101"), (0, "99"), (0, "1000000000"), (0, "1_01")):
            with self.subTest(output=output):
                run.return_value = subprocess.CompletedProcess([], rc, output, "")
                with self.assertRaisesRegex(ProvisionError, "next VMID"):
                    _get_next_vmid("pve1", "root", [])
        run.return_value = subprocess.CompletedProcess([], 0, "101\n", "")
        self.assertEqual(_get_next_vmid("pve1", "root", []), 101)

    def test_same_guest_identity_cannot_be_provisioned_twice(self) -> None:
        with guest_provisioning_locks("pve1", "10.0.0.50", "web-1"):
            with self.assertRaisesRegex(ProvisionError, "already provisioning"):
                with guest_provisioning_locks("pve1", "10.0.0.50", "web-1"):
                    pass

    def test_distinct_guest_identities_can_hold_locks_together(self) -> None:
        with guest_provisioning_locks("pve1", "10.0.0.50", "web-1"):
            with guest_provisioning_locks("pve1", "10.0.0.51", "web-2"):
                pass

    def test_vmid_collisions_are_retried_until_creation_succeeds(self) -> None:
        for prefix in ("qm create {} failed:", "Container creation failed for VMID {}:"):
            with self.subTest(prefix=prefix):
                attempts: list[int] = []
                next_ids = iter([101, 102])

                def create_guest(*, vmid: int) -> None:
                    attempts.append(vmid)
                    if vmid < 102:
                        raise ProvisionError(
                            f"{prefix.format(vmid)} guest {vmid} already exists"
                        )

                vmid = _create_with_vmid_retry(
                    create_guest,
                    lambda: next(next_ids),
                    {"vmid": 100},
                )

                self.assertEqual(vmid, 102)
                self.assertEqual(attempts, [100, 101, 102])

    def test_post_creation_failure_containing_collision_text_is_not_retried(self) -> None:
        create = MagicMock(side_effect=ProvisionError(
            "qm resize 100 scsi0 20G completion is uncertain: file already exists"
        ))
        next_id = MagicMock(return_value=101)
        with self.assertRaisesRegex(ProvisionError, "completion is uncertain"):
            _create_with_vmid_retry(create, next_id, {"vmid": 100})
        create.assert_called_once_with(vmid=100)
        next_id.assert_not_called()

    def test_non_collision_creation_error_is_not_retried(self) -> None:
        with self.assertRaisesRegex(ProvisionError, "storage unavailable"):
            _create_with_vmid_retry(
                lambda **_kwargs: (_ for _ in ()).throw(
                    ProvisionError("storage unavailable")
                ),
                lambda: 101,
                {"vmid": 100},
            )

    @patch("lib.proxmox.guest._proxmox_ssh_command", return_value=["ssh"])
    @patch("lib.proxmox.guest.subprocess.Popen")
    def test_remote_identity_locks_are_held_until_context_exit(
        self, popen, build_command
    ) -> None:
        process = popen.return_value
        stdin = process.stdin
        process.stdout.readline.return_value = "basaltwater-lock-ready\n"
        process.communicate.return_value = ("", "")

        with remote_proxmox_locks(
            "pve1",
            "root",
            [],
            ["address|10.0.0.50", "hostname|web-1"],
            wait=False,
            description="guest web-1",
        ):
            stdin.close.assert_not_called()

        stdin.close.assert_called_once_with()
        remote_command = build_command.call_args.args[3]
        self.assertEqual(remote_command.count("flock --exclusive --nonblock"), 2)
        self.assertIn("basaltwater-lock-ready", remote_command)
        self.assertIn("cat >/dev/null", remote_command)

    @patch("lib.proxmox.guest._proxmox_ssh_command", return_value=["ssh"])
    @patch("lib.proxmox.guest.subprocess.Popen")
    def test_remote_identity_lock_conflict_is_reported(self, popen, _build) -> None:
        process = popen.return_value
        process.stdout.readline.return_value = ""
        process.communicate.return_value = ("", "basaltwater lock busy: guest web-1")
        process.returncode = 75

        with self.assertRaisesRegex(ProvisionError, "lock busy"):
            with remote_proxmox_locks(
                "pve1",
                "root",
                [],
                ["address|10.0.0.50"],
                wait=False,
                description="guest web-1",
            ):
                pass

    @patch("lib.proxmox.guest._proxmox_ssh_command", return_value=["ssh"])
    @patch("lib.proxmox.guest.subprocess.Popen")
    def test_remote_admission_lock_waits_for_the_current_creator(
        self, popen, build_command
    ) -> None:
        process = popen.return_value
        process.stdout.readline.return_value = "basaltwater-lock-ready\n"
        process.communicate.return_value = ("", "")

        with remote_proxmox_locks(
            "pve1",
            "root",
            [],
            ["guest-admission"],
            wait=True,
            description="guest capacity admission",
        ):
            pass

        remote_command = build_command.call_args.args[3]
        self.assertIn("flock --exclusive 9", remote_command)
        self.assertNotIn("--nonblock", remote_command)


class TestGuestSshKeyResolution(unittest.TestCase):
    def _write_identity(self, directory: str, name: str) -> str:
        private_key = os.path.join(directory, name)
        with open(private_key, "w", encoding="utf-8") as file_obj:
            file_obj.write("private")
        with open(private_key + ".pub", "w", encoding="utf-8") as file_obj:
            file_obj.write("ssh-ed25519 AAAA...\n")
        return private_key

    def test_guest_key_reports_accounts_and_fingerprint_without_the_comment(self) -> None:
        with tempfile.TemporaryDirectory() as home:
            path = self._write_identity(home, "guest") + ".pub"
            key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA test-comment"
            with open(path, "w", encoding="utf-8") as target:
                target.write(key + "\n")
            for user, accounts in ((None, "root"), ("agent", "root and agent")):
                with redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(read_guest_public_key(path, setup_user=user), key)
                self.assertIn(f"for {accounts}: SHA256:", output.getvalue())
                self.assertNotIn("test-comment", output.getvalue())
                self.assertNotIn("AAAAC3", output.getvalue())
            for invalid in ("private", key + "\n" + key, key + "x" * 16384):
                with open(path, "w", encoding="utf-8") as target:
                    target.write(invalid)
                with self.assertRaises(ProvisionError):
                    read_guest_public_key(path)
            with open(path, "w", encoding="utf-8") as target:
                target.write(key + "\n")
            missing = FileNotFoundError(2, "No such file or directory", "ssh-keygen")
            with patch("lib.ssh_enrollment.subprocess.run", side_effect=missing), \
                    self.assertRaisesRegex(ProvisionError, "ssh-keygen"):
                read_guest_public_key(path)

    def test_implicit_identity_skips_node_key_and_aliases(self) -> None:
        with tempfile.TemporaryDirectory() as home:
            directory = os.path.join(home, ".ssh")
            os.mkdir(directory)
            node = self._write_identity(directory, "id_ed25519")
            alias = os.path.join(home, "node")
            os.link(node, alias)
            for path in (node, alias):
                self.assertIsNone(resolve_guest_ssh_key(home=home, node_key=path))
            guest = self._write_identity(directory, "id_ecdsa")
            self.assertEqual(resolve_guest_ssh_key(home=home, node_key=alias), guest)
            with open(guest + ".pub", "w", encoding="utf-8") as public:
                public.write("ssh-ed25519 AAAA... different-comment\n")
            self.assertIsNone(resolve_guest_ssh_key(home=home, node_key=node))

    def test_falls_back_to_default_identity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ssh_dir = os.path.join(tmp, ".ssh")
            os.makedirs(ssh_dir)
            default_key = self._write_identity(ssh_dir, "id_ed25519")

            self.assertEqual(resolve_guest_ssh_key(home=tmp), default_key)

    def test_returns_none_without_a_complete_identity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(resolve_guest_ssh_key(home=tmp))


class TestWaitForGuestSsh(unittest.TestCase):
    @patch("lib.proxmox.guest.socket.create_connection")
    def test_controller_probe_closes_connection(self, mock_connect) -> None:
        self.assertTrue(_guest_ssh_reachable_from_controller("192.0.2.40"))
        mock_connect.assert_called_once_with(("192.0.2.40", 22), timeout=3)
        mock_connect.return_value.__exit__.assert_called_once()

    @patch("lib.proxmox.guest.socket.create_connection", side_effect=TimeoutError)
    def test_controller_probe_reports_unreachable(self, mock_connect) -> None:
        self.assertFalse(_guest_ssh_reachable_from_controller("192.0.2.40"))

    @patch("lib.proxmox.guest.socket.create_connection", side_effect=ConnectionRefusedError)
    def test_closed_port_counts_as_occupied_but_not_ready(self, mock_connect) -> None:
        self.assertTrue(_guest_ssh_reachable_from_controller("192.0.2.40", count_refusal=True))
        self.assertFalse(_guest_ssh_reachable_from_controller("192.0.2.40"))

    @patch("lib.proxmox.guest.socket.create_connection")
    def test_controller_probe_rejects_invalid_addresses(self, mock_connect) -> None:
        with self.assertRaisesRegex(ProvisionError, "Invalid guest IPv4"):
            _guest_ssh_reachable_from_controller("untrusted.example")
        mock_connect.assert_not_called()

    @patch("lib.proxmox.guest._ssh_run")
    def test_returns_when_probe_succeeds(self, mock_run) -> None:
        mock_run.return_value = MagicMock(returncode=0, stdout="READY\n", stderr="")

        _wait_for_guest_ssh("10.0.0.50", "10.0.0.1", "root", [], timeout=3)

        mock_run.assert_called_once()
        self.assertTrue(mock_run.call_args.kwargs["quiet"])

    @patch("lib.proxmox.guest._guest_ssh_reachable_from_controller", return_value=True)
    @patch("lib.proxmox.guest._ssh_run")
    def test_controller_readiness_accepts_node_blocked_by_guest_firewall(
        self, mock_run, mock_controller,
    ) -> None:
        mock_run.return_value = MagicMock(returncode=124, stdout="", stderr="timeout")
        _wait_for_guest_ssh("192.0.2.40", "192.0.2.10", "root", [], timeout=3)
        mock_controller.assert_called_once_with("192.0.2.40")

    @patch("lib.proxmox.guest.time.sleep")
    @patch("lib.proxmox.guest.time.monotonic", side_effect=[0, 0, 4])
    @patch("lib.proxmox.guest._guest_ssh_reachable_from_controller", return_value=False)
    @patch("lib.proxmox.guest._ssh_run")
    def test_unreachable_from_both_paths_times_out(
        self, mock_run, mock_controller, _mock_clock, _mock_sleep,
    ) -> None:
        mock_run.return_value = MagicMock(returncode=124, stdout="", stderr="timeout")
        with self.assertRaisesRegex(ProvisionError, "Timed out after 3s"):
            _wait_for_guest_ssh("192.0.2.40", "192.0.2.10", "root", [], timeout=3)
        mock_controller.assert_called_once()

    @patch("lib.proxmox.guest._guest_ssh_reachable_from_controller")
    @patch("lib.proxmox.guest._ssh_run")
    def test_dry_run_skips_probe(self, mock_run, mock_controller) -> None:
        _wait_for_guest_ssh("10.0.0.50", "10.0.0.1", "root", [], dry_run=True)
        mock_run.assert_not_called()
        mock_controller.assert_not_called()


class TestProxmoxSshRun(unittest.TestCase):
    @patch("lib.proxmox.guest.get_ssh_control_path", return_value="/tmp/control.sock")
    @patch("lib.proxmox.guest.subprocess.run")
    def test_streamed_input_reuses_the_control_connection(
        self, mock_run, _mock_control_path
    ) -> None:
        mock_run.return_value = subprocess.CompletedProcess(
            ["ssh"], 0, stdout="", stderr=""
        )

        _ssh_run(
            "192.0.2.10",
            "root",
            [
                "-o",
                "UserKnownHostsFile=/workspace/known_hosts",
                "-i",
                "/keys/proxmox",
            ],
            "cat > /tmp/payload",
            input_data="payload",
        )

        command = mock_run.call_args.args[0]
        self.assertIn("UserKnownHostsFile=/workspace/known_hosts", command)
        self.assertIn("ControlMaster=auto", command)
        self.assertIn("ControlPath=/tmp/control.sock", command)
        self.assertEqual(mock_run.call_args.kwargs["input"], "payload")

    @patch("lib.proxmox.guest.ssh_batch_mode", return_value=False)
    @patch("lib.proxmox.guest.get_ssh_control_path", return_value="/tmp/control.sock")
    @patch("lib.proxmox.guest.subprocess.run")
    def test_interactive_node_passphrase_prompt_has_no_wall_clock_timeout(
        self, mock_run, _mock_control_path, _mock_batch_mode
    ) -> None:
        mock_run.return_value = subprocess.CompletedProcess(
            ["ssh"], 0, stdout="", stderr=""
        )

        _ssh_run("192.0.2.10", "root", [], "hostname -s")

        self.assertIsNone(mock_run.call_args.kwargs["timeout"])


class TestProvisionedGuestHostKeyEnrollment(unittest.TestCase):
    @patch("lib.proxmox.guest.get_workspace_known_hosts_path", return_value="/workspace/known_hosts")
    @patch("lib.proxmox.guest.pin_verified_ed25519_key", return_value=["workspace", "user"])
    @patch("lib.proxmox.guest._ssh_run")
    def test_fresh_enrollment_reads_the_created_guest_by_id(self, run, pin, _path):
        key = "ssh-ed25519 SYNTHETIC test"
        alternate_keys = ["ecdsa-sha2-nistp256 ECDSA test", "ssh-rsa RSA test"]
        output = "\n\n".join([key, *alternate_keys]) + "\n"
        for tool, response, command, expected_keys in (
            ("pct", key + "\n", "pct exec 105 --", []),
            ("qm", json.dumps({"exited": 1, "exitcode": 0, "out-data": output}),
             "qm guest exec 105 --timeout 15 --synchronous 1 --", alternate_keys),
        ):
            with self.subTest(tool=tool):
                run.return_value = subprocess.CompletedProcess([], 0, response, "")
                enroll_provisioned_guest_host_keys(
                    "192.0.2.40", "192.0.2.10", "root", ["node-options"],
                    tool=tool, vmid=105, new_guest=True,
                )
                self.assertEqual(run.call_args.args[:3], ("192.0.2.10", "root", ["node-options"]))
                args = shlex.split(run.call_args.args[3])
                self.assertEqual(args[:-1], command.split() + ["/bin/sh", "-c"])
                for algorithm in ("ed25519", "ecdsa", "rsa"):
                    self.assertIn(f"/etc/ssh/ssh_host_{algorithm}_key.pub", args[-1])
                pin.assert_called_once_with(
                    "192.0.2.40", key, ["/workspace/known_hosts", "~/.ssh/known_hosts"],
                    additional_public_keys=expected_keys,
                    confirm_replacement=ANY,
                )
                # Saved keys belong to an earlier machine at this address.
                output_text = io.StringIO()
                with patch("builtins.input", side_effect=AssertionError("prompted")), \
                        redirect_stdout(output_text):
                    self.assertTrue(pin.call_args.kwargs["confirm_replacement"]("conflict\nProxmox reports KEY."))
                self.assertIn("earlier machine at 192.0.2.40", output_text.getvalue())
                self.assertIn("Proxmox reports KEY.", output_text.getvalue())
                pin.reset_mock()

    @patch("lib.proxmox.guest.require_replaceable_pins")
    @patch("lib.proxmox.guest._guest_ssh_reachable_from_controller", return_value=False)
    @patch("lib.proxmox.guest._ssh_run")
    def test_new_guest_address_must_be_unused_and_repinnable(self, run, reachable, pins):
        def check():
            require_unused_guest_address("192.0.2.40", "192.0.2.10", "root", ["node-options"])

        run.return_value = subprocess.CompletedProcess([], 0, "NO_REPLY\n", "")
        check()
        pins.assert_called_once()
        self.assertEqual("192.0.2.40", pins.call_args.args[0])
        pins.side_effect = RuntimeError("Review marked entries")
        with self.assertRaisesRegex(ProvisionError, "Review marked entries"):
            check()

        pins.reset_mock()
        for node_sees, controller_sees in (("IN_USE\n", False), ("NO_REPLY\n", True)):
            with self.subTest(node=node_sees, controller=controller_sees):
                run.return_value = subprocess.CompletedProcess([], 0, node_sees, "")
                reachable.return_value = controller_sees
                with self.assertRaisesRegex(ProvisionError, "already answers at 192.0.2.40"):
                    check()
        reachable.return_value = False
        for rc, status in ((0, "ASSIGNED"), (0, ""), (255, "NO_REPLY")):
            with self.subTest(rc=rc, status=status):
                run.return_value = subprocess.CompletedProcess([], rc, status, "")
                with self.assertRaises(ProvisionError):
                    check()
        pins.assert_not_called()

    def test_address_inventory_includes_stopped_and_pending_guests_but_not_snapshots(self):
        with tempfile.TemporaryDirectory() as nodes:
            for kind in ("qemu-server", "lxc"):
                os.makedirs(os.path.join(nodes, "node", kind))
            for kind, data, expected in (
                ("lxc", "net1: name=eth1,ip=192.0.2.4/24,type=veth", "ASSIGNED"),
                ("qemu-server", "[PENDING]\nipconfig1: ip=192.0.2.4/24", "ASSIGNED"),
                ("qemu-server", "ipconfig0: ip=192.0.2.40/24\n[old]\nipconfig0: ip=192.0.2.4/24", "NO_REPLY"),
            ):
                path = os.path.join(nodes, "node", kind, "123.conf")
                with open(path, "w") as config:
                    config.write(data)
                with self.subTest(data=data), patch.object(sys, "argv", ["-", nodes, "192.0.2.4"]), \
                     patch("subprocess.run", return_value=subprocess.CompletedProcess([], 1)), \
                     patch("socket.create_connection", side_effect=TimeoutError()), \
                     redirect_stdout(io.StringIO()) as output:
                    try:
                        exec(_CHECK_GUEST_ADDRESS, {})
                    except SystemExit as exc:
                        self.assertEqual(exc.code, 0)
                    self.assertEqual(output.getvalue().strip(), expected)
                os.unlink(path)

    def test_address_check_runs_ping_and_tcp_probes_concurrently(self):
        with tempfile.TemporaryDirectory() as nodes:
            for kind in ("qemu-server", "lxc"):
                os.makedirs(os.path.join(nodes, "node", kind))

            probes_ready = Barrier(2, timeout=5)

            def ping(*_args, **_kwargs):
                probes_ready.wait()
                return subprocess.CompletedProcess([], 1)

            def tcp(*_args, **_kwargs):
                probes_ready.wait()
                raise TimeoutError()

            with (
                patch.object(sys, "argv", ["-", nodes, "192.0.2.4"]),
                patch("subprocess.run", side_effect=ping),
                patch("socket.create_connection", side_effect=tcp),
                redirect_stdout(io.StringIO()) as output,
            ):
                exec(_CHECK_GUEST_ADDRESS, {})
            self.assertEqual(output.getvalue().strip(), "NO_REPLY")

    @patch("lib.proxmox.guest.require_replaceable_pins")
    def test_require_unused_guest_address_overlaps_node_and_controller_probes(self, _pins):
        probes_ready = Barrier(2, timeout=5)

        def probe_node(*_args, **_kwargs):
            probes_ready.wait()
            return subprocess.CompletedProcess([], 0, "NO_REPLY\n", "")

        def probe_controller(*_args, **_kwargs):
            probes_ready.wait()
            return False

        with (
            patch("lib.proxmox.guest._ssh_run", side_effect=probe_node),
            patch("lib.proxmox.guest._guest_ssh_reachable_from_controller", side_effect=probe_controller),
        ):
            require_unused_guest_address("192.0.2.40", "192.0.2.10", "root", [])

    @patch("lib.proxmox.guest._ssh_opts", return_value=["node-options"])
    @patch("lib.proxmox.guest._ssh_run")
    @patch("lib.proxmox.guest.pin_verified_ed25519_key")
    @patch("lib.proxmox.guest.ssh_batch_mode", return_value=False)
    def test_saved_guest_refresh_prompts_only_in_interactive_setup(self, batch_mode, pin, run, _opts):
        key = "ssh-ed25519 SYNTHETIC test"
        run.return_value = subprocess.CompletedProcess([], 0, key + "\n", "")
        pin.return_value = ["workspace", "user"]

        def refresh(**kwargs):
            refresh_managed_guest_host_keys(
                "192.0.2.40", "192.0.2.10", "root", "/keys/proxmox",
                tool="pct", vmid=105, **kwargs,
            )

        refresh()
        confirm = pin.call_args.kwargs["confirm_replacement"]
        for answer, accepted in (("yes", True), ("", False), ("n", False)):
            with self.subTest(answer=answer), patch("builtins.input", return_value=answer) as prompt:
                self.assertIs(confirm("Proxmox reports Ed25519 SHA256:EXAMPLE."), accepted)
                prompt.assert_called_once_with("Accept this SSH host key and continue setup? [y/N] ")
        for interrupted in (EOFError, KeyboardInterrupt):
            with self.subTest(interrupted=interrupted), patch("builtins.input", side_effect=interrupted):
                self.assertFalse(confirm("Proxmox reports Ed25519 SHA256:EXAMPLE."))

        batch_mode.return_value = True
        refresh()
        self.assertIsNone(pin.call_args.kwargs["confirm_replacement"])

        run.reset_mock()
        pin.reset_mock()
        refresh(dry_run=True)
        run.assert_not_called()
        pin.assert_not_called()

    @patch("lib.proxmox.guest._ssh_opts", return_value=["node-options"])
    @patch("lib.proxmox.guest._ssh_run")
    @patch("lib.proxmox.guest.pin_verified_ed25519_key")
    def test_missing_or_unsuccessful_identity_stops_cached_refresh(self, pin, run, opts):
        for vmid, returncode, stdout in (
            (None, 0, ""),
            (105, 1, ""),
            (105, 0, "invalid JSON"),
            (105, 0, '{"exited":0,"out-data":"key"}'),
            (105, 0, '{"exited":1,"exitcode":1,"out-data":"key"}'),
            (105, 0, '{"exited":1,"exitcode":0,"out-truncated":1,"out-data":"key"}'),
            (105, 0, '{"exited":1,"exitcode":0,"out-data":""}'),
        ):
            with self.subTest(vmid=vmid, returncode=returncode, stdout=stdout):
                run.reset_mock(return_value=True)
                run.return_value = subprocess.CompletedProcess([], returncode, stdout, "")
                with self.assertRaises(ProvisionError):
                    refresh_managed_guest_host_keys(
                        "192.0.2.40", "192.0.2.10", "root", "/keys/proxmox",
                        tool="qm", vmid=vmid,
                    )
                self.assertEqual(run.call_count, int(vmid is not None))
                pin.assert_not_called()
                opts.assert_called_with("/keys/proxmox")


class TestGuestRouteRepair(unittest.TestCase):
    @patch("lib.proxmox.guest.ssh_batch_mode", return_value=True)
    @patch("lib.proxmox.guest.ensure_remote_sudo", return_value=True)
    @patch("lib.proxmox.guest.build_ssh_command", return_value=["ssh"])
    @patch("lib.proxmox.guest.subprocess.run")
    def test_existing_route_is_left_in_place(
        self,
        mock_run,
        mock_build,
        _mock_sudo,
        _mock_batch_mode,
    ):
        mock_run.return_value = subprocess.CompletedProcess(
            ["ssh"], 0, stdout="already\n", stderr=""
        )

        ensure_guest_ipv4_route(
            "192.168.0.41/24",
            "192.168.0.1",
            "agent",
            "/keys/agent",
        )

        mock_build.assert_called_once()
        self.assertEqual(mock_build.call_args.args[1], "agent")
        self.assertIn("192.168.0.41", mock_build.call_args.kwargs["remote_command"])
        self.assertIn("192.168.0.1", mock_build.call_args.kwargs["remote_command"])
        self.assertTrue(mock_build.call_args.kwargs["batch_mode"])
        mock_run.assert_called_once_with(
            ["ssh"],
            capture_output=True,
            text=True,
            timeout=60,
        )

    @patch("lib.proxmox.guest.ensure_remote_sudo", return_value=True)
    @patch("lib.proxmox.guest.build_ssh_command", return_value=["ssh"])
    @patch("lib.proxmox.guest.subprocess.run")
    def test_repairs_missing_route(self, mock_run, _mock_build, _mock_sudo):
        mock_run.return_value = subprocess.CompletedProcess(
            ["ssh"], 0, stdout="repaired\n", stderr=""
        )

        ensure_guest_ipv4_route(
            "192.168.0.41/24",
            "192.168.0.1",
            "agent",
            "/keys/agent",
        )

        self.assertIn(
            'sudo -n ip -4 route replace default via "$gateway"',
            _mock_build.call_args.kwargs["remote_command"],
        )
        mock_run.assert_called_once()

    @patch("lib.proxmox.guest.ssh_batch_mode", return_value=False)
    @patch("lib.proxmox.guest.ensure_remote_sudo", return_value=True)
    @patch("lib.proxmox.guest.build_ssh_command", return_value=["ssh"])
    @patch("lib.proxmox.guest.subprocess.run")
    def test_interactive_guest_passphrase_prompt_has_no_wall_clock_timeout(
        self,
        mock_run,
        _mock_build,
        _mock_sudo,
        _mock_batch_mode,
    ) -> None:
        mock_run.return_value = subprocess.CompletedProcess(
            ["ssh"], 0, stdout="already\n", stderr=""
        )

        ensure_guest_ipv4_route(
            "192.168.0.41/24",
            "192.168.0.1",
            "agent",
            "/keys/agent",
        )

        self.assertIsNone(mock_run.call_args.kwargs["timeout"])

    @patch("lib.proxmox.guest.ensure_remote_sudo", return_value=True)
    @patch("lib.proxmox.guest.build_ssh_command", return_value=["ssh"])
    @patch("lib.proxmox.guest.subprocess.run")
    def test_route_failure_is_reported(self, mock_run, _mock_build, _mock_sudo):
        mock_run.return_value = subprocess.CompletedProcess(
            ["ssh"], 1, stdout="", stderr="route failed"
        )

        with self.assertRaisesRegex(ProvisionError, "route failed"):
            ensure_guest_ipv4_route(
                "192.168.0.41/24",
                "192.168.0.1",
                "agent",
                "/keys/agent",
            )


class TestGuestNetworkDefaults(unittest.TestCase):
    @patch("lib.proxmox.guest._ssh_run")
    def test_gateway_prefers_default_route_on_selected_bridge(self, mock_run) -> None:
        mock_run.return_value = MagicMock(
            returncode=0,
            stdout=(
                "default via 10.0.0.1 dev vmbr0 proto static\n"
                "2: vmbr0 inet 10.0.0.10/24 scope global vmbr0\n"
            ),
            stderr="",
        )

        gateway = _get_guest_gateway(
            "10.0.0.10",
            "root",
            [],
            "vmbr0",
            ipaddress.IPv4Interface("10.0.0.50/24"),
        )

        self.assertEqual(gateway, "10.0.0.1")

    @patch("lib.proxmox.guest._ssh_run")
    def test_gateway_uses_bridge_address_for_isolated_network(self, mock_run) -> None:
        mock_run.return_value = MagicMock(
            returncode=0,
            stdout=(
                "default via 10.0.0.1 dev vmbr0 proto static\n"
                "3: sdn-private inet 172.20.0.254/24 scope global sdn-private\n"
            ),
            stderr="",
        )

        gateway = _get_guest_gateway(
            "10.0.0.10",
            "root",
            [],
            "sdn-private",
            ipaddress.IPv4Interface("172.20.0.50/24"),
        )

        self.assertEqual(gateway, "172.20.0.254")

    @patch("lib.proxmox.guest._ssh_run")
    def test_dns_prefers_node_values_and_falls_back_to_gateway(self, mock_run) -> None:
        mock_run.return_value = MagicMock(
            returncode=0,
            stdout="127.0.0.53\n",
            stderr="",
        )

        nameservers = _get_host_nameservers(
            "10.0.0.10",
            "root",
            [],
            bridge="sdn-private",
            fallback_gateway="172.20.0.254",
        )

        self.assertEqual(nameservers, ["172.20.0.254"])
        self.assertIn("resolvectl dns sdn-private", mock_run.call_args.args[3])


class TestProbeProxmoxHost(unittest.TestCase):
    @staticmethod
    def _probe_payload(
        *,
        bridges: str = "vmbr1\nvmbr0\n",
        storage: str = json.dumps([
            {"storage": "local", "type": "dir", "active": 1, "enabled": 1, "content": "iso,vztmpl,backup"},
            {"storage": "local-lvm", "type": "lvmthin", "active": 1, "enabled": 1, "content": "rootdir,images"},
            {"storage": "backup", "type": "dir", "active": 0, "enabled": 0, "content": "backup"},
            {"storage": "archive", "type": "nfs", "active": 0, "enabled": 1, "content": "images,vztmpl"},
        ]),
        node_name: str = "pve1\n",
        routes: str = '[{"dev":"vmbr1","gateway":"10.0.0.1"}]',
        nameservers: str = "1.1.1.1\n8.8.8.8\n",
    ) -> str:
        return json.dumps({
            "bridges": {"rc": 0, "stdout": bridges, "stderr": ""},
            "storage": {"rc": 0, "stdout": storage, "stderr": ""},
            "node_name": {"rc": 0, "stdout": node_name, "stderr": ""},
            "routes": {"rc": 0, "stdout": routes, "stderr": ""},
            "nameservers": {"rc": 0, "stdout": nameservers, "stderr": ""},
        })

    @patch("lib.proxmox.guest._ssh_run")
    def test_discovers_defaults_and_storage_content(self, mock_run) -> None:
        mock_run.return_value = MagicMock(
            stdout=self._probe_payload(),
            returncode=0,
            stderr="",
        )

        facts = probe_proxmox_host("10.0.0.10", "root")

        mock_run.assert_called_once()
        self.assertEqual(facts.node_name, "pve1")
        self.assertEqual(facts.default_bridge, "vmbr1")
        self.assertEqual(facts.default_root_storage, "local-lvm")
        self.assertEqual(facts.default_template_storage, "local")
        self.assertEqual(facts.gateway, "10.0.0.1")
        self.assertEqual(facts.nameservers, ["1.1.1.1", "8.8.8.8"])
        self.assertEqual(facts.bridges, ["vmbr0", "vmbr1"])
        self.assertIn(
            "ip -o link show type bridge",
            mock_run.call_args.kwargs["input_data"],
        )
        self.assertEqual(
            {pool.name: (pool.status, pool.content) for pool in facts.storage_pools},
            {
                "local": ("active", ["vztmpl"]),
                "local-lvm": ("active", ["images", "rootdir"]),
                "backup": ("disabled", []),
                "archive": ("inactive", []),
            },
        )

    @patch("lib.proxmox.guest._ssh_run")
    def test_non_bridge_route_does_not_seed_an_unrelated_bridge(self, mock_run) -> None:
        mock_run.return_value = subprocess.CompletedProcess(
            [],
            0,
            self._probe_payload(
                bridges="vmbr0\n",
                storage="[]",
                routes='[{"dev":"eno1"}]',
                nameservers="",
            ),
            "",
        )
        facts = probe_proxmox_host("192.0.2.10")
        mock_run.assert_called_once()
        self.assertIsNone(facts.default_bridge)
        self.assertIsNone(facts.gateway)

    def test_probe_script_runs_one_storage_query_alongside_network_commands(self) -> None:
        probes_ready = Barrier(2, timeout=5)

        def probe(cmd, **_kwargs):
            if cmd[0] == "ip" or cmd[:2] == ["sh", "-c"] and cmd[2].startswith("pvesh get "):
                probes_ready.wait()
            return subprocess.CompletedProcess(cmd, 0, "ok\n", "")

        with patch("subprocess.run", side_effect=probe) as run, redirect_stdout(io.StringIO()) as output:
            exec(_PROBE_PROXMOX_HOST_SCRIPT, {})
        payload = json.loads(output.getvalue())
        self.assertEqual(
            set(payload),
            {"bridges", "storage", "node_name", "routes", "nameservers"},
        )
        self.assertEqual(
            [call.args[0] for call in run.call_args_list if "pves" in " ".join(call.args[0])],
            [["sh", "-c", 'pvesh get "/nodes/$(hostname -s)/storage" --output-format json']],
        )

    @patch("lib.proxmox.guest._ssh_run")
    def test_malformed_storage_fails_discovery(self, mock_run) -> None:
        mock_run.return_value = subprocess.CompletedProcess([], 0, self._probe_payload(storage="{}"), "")
        with self.assertRaisesRegex(ProvisionError, "invalid storage data"):
            probe_proxmox_host("192.0.2.10")

    @patch("lib.proxmox.guest._ssh_run")
    def test_storage_content_cache_reuses_pvesm_status_across_lookups(self, mock_run) -> None:
        mock_run.return_value = subprocess.CompletedProcess(
            [],
            0,
            "Name Type Status\nlocal-lvm lvmthin active\nbulk-lvm lvmthin active\n",
            "",
        )
        with proxmox_storage_content_cache():
            self.assertEqual(_resolve_storage_pool("local-lvm", "10.0.0.10", "root", [], "images"), "local-lvm")
            self.assertEqual(_resolve_storage_pool("bulk-lvm", "10.0.0.10", "root", [], "images", strict_content=True), "bulk-lvm")
            self.assertTrue(_storage_pool_supports_content("bulk-lvm", "images", "10.0.0.10", "root", []))
        mock_run.assert_called_once()

    @patch("lib.proxmox.guest._ssh_run")
    def test_dry_run_returns_sample_defaults(self, mock_run) -> None:
        facts = probe_proxmox_host("10.0.0.10", "root", dry_run=True)

        self.assertEqual(facts.default_bridge, "vmbr0")
        self.assertEqual(facts.default_root_storage, "local-lvm")
        self.assertEqual(facts.default_template_storage, "local")
        self.assertEqual([pool.content for pool in facts.storage_pools], [["vztmpl"], ["images", "rootdir"]])
        mock_run.assert_not_called()


class TestProbeProxmoxCluster(unittest.TestCase):
    @patch("lib.proxmox.guest.probe_proxmox_host")
    @patch("lib.proxmox.guest._get_corosync_config")
    def test_duplicate_discovery_does_not_return_partial_inventory(self, config, probe) -> None:
        config.return_value = """
          node { name: first ring0_addr: 192.0.2.10 }
          node { name: second ring0_addr: 192.0.2.11 }
        """
        probe.side_effect = [MagicMock(node_name="first"), MagicMock(node_name="FIRST")]
        with self.assertRaisesRegex(ProvisionError, "duplicate"):
            probe_proxmox_cluster("192.0.2.10")

    def test_parse_corosync_config_extracts_nodes(self) -> None:
        cluster_name, members = _parse_corosync_config(
            """
            totem {
              cluster_name: homelab
            }
            nodelist {
              node {
                name: pve1
                ring0_addr: 10.0.0.10
              }
              node {
                name: pve2
                ring0_addr: 10.0.0.11
              }
            }
            """
        )

        self.assertEqual(cluster_name, "homelab")
        self.assertEqual(
            members,
            [("pve1", "10.0.0.10"), ("pve2", "10.0.0.11")],
        )

    @patch("lib.proxmox.guest.probe_proxmox_host")
    @patch("lib.proxmox.guest._get_corosync_config")
    def test_cluster_probe_discovers_each_node(self, mock_corosync, mock_probe_host) -> None:
        mock_corosync.return_value = """
        nodelist {
          node {
            name: pve1
            ring0_addr: 10.0.0.10
          }
          node {
            name: pve2
            ring0_addr: 10.0.0.11
          }
        }
        """
        mock_probe_host.side_effect = [
            MagicMock(
                node_name="pve1",
                default_root_storage="local-lvm",
                default_template_storage="local",
                default_bridge="vmbr0",
            ),
            MagicMock(
                node_name="pve2",
                default_root_storage="shared-lvm",
                default_template_storage="local",
                default_bridge="vmbr1",
            ),
        ]

        hosts = probe_proxmox_cluster(
            "10.0.0.10",
            user="root",
            hosted_key="/keys/proxmox",
            tags=["prod"],
        )

        self.assertEqual([host.name for host in hosts], ["pve1", "pve2"])
        self.assertEqual([host.address for host in hosts], ["10.0.0.10", "10.0.0.11"])
        self.assertEqual(hosts[0].tags, ["prod"])
        self.assertEqual(hosts[1].default_storage, "shared-lvm")


if __name__ == "__main__":
    unittest.main()

"""Tests for scoped SSH connection reuse and failure handling."""

from __future__ import annotations

import os
from pathlib import Path
import socket
import subprocess
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from lib.builds.client import BuildHostClient, BuildHostConnectionError
from lib.builds.target_client import BuildTargetClient, TargetConnectionError
from lib.ssh_control_session import SSHControlError, SSHControlSession
from lib.ssh_utils import build_ssh_command, reuse_strict_root_connection, strict_ssh_transport


class TestSSHControlSession(unittest.TestCase):
    options = ["/usr/bin/ssh", "-F", "/dev/null", "-o", "StrictHostKeyChecking=yes",
               "-o", "ProxyCommand=none", "-o", "ControlPath=none"]
    selected_options = [*options, "-i", "/selected/identity", "-o", "IdentityFile=none",
                        "-o", "UserKnownHostsFile=/selected/workspace name/known_hosts",
                        "-o", "IdentitiesOnly=yes", "-o", "IdentityAgent=none", "-o", "ForwardAgent=no"]
    selected_key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    other_key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIBERERERERERERERERERERERERERERERERERERERERER"
    encrypted = b"Load key: incorrect passphrase supplied to decrypt private key\n"
    destination = "deploy@192.0.2.10"

    @patch("lib.ssh_control_session.stat.S_ISSOCK", return_value=True)
    @patch("lib.ssh_control_session.subprocess.Popen")
    def test_one_master_serves_multiple_commands_and_closes_with_scope(self, popen, _is_socket):
        master = popen.return_value
        master.poll.return_value = None
        master.wait.side_effect = [subprocess.TimeoutExpired("ssh", 0.25), 0]

        def publish_socket(command, **_kwargs):
            Path(command[command.index("-S", 6) + 1]).touch()
            return master

        popen.side_effect = publish_socket
        with SSHControlSession() as connection:
            for _ in range(30):
                command = connection.command(self.options, self.destination, deadline=time.monotonic() + 1)
                self.assertEqual(command[1:3], ["-S", popen.call_args.args[0][8]])
                self.assertLess(command.index("ProxyCommand=/bin/false"), command.index("ProxyCommand=none"))
            directory = Path(command[2]).parent
            self.assertEqual(directory.stat().st_mode & 0o777, 0o700)
            popen.assert_called_once()
            master_args = popen.call_args.args[0]
            self.assertIn("ControlMaster=yes", master_args)
            self.assertIn("ControlPersist=no", master_args)
            self.assertIn("StrictHostKeyChecking=yes", master_args)
            self.assertIn("-N", master_args)
            self.assertNotIn("ProxyCommand=/bin/false", master_args)
            self.assertEqual(master_args[-1], self.destination)
            with self.assertRaisesRegex(ValueError, "different destination"):
                connection.command(self.options, "root@192.0.2.10", deadline=time.monotonic() + 1)
        self.assertFalse(directory.exists())
        master.terminate.assert_called_once()
        master.kill.assert_called_once()
        connection.close()
        master.terminate.assert_called_once()

    @patch("lib.ssh_control_session.subprocess.Popen")
    def test_failed_startup_removes_private_socket_directory_and_diagnostic_pipe(self, popen):
        popen.return_value.poll.return_value = 255
        for diagnostic, reason in (
            (b"Host key verification failed.\r\n", "Host-key verification failed"),
            (b"Load key /proc/1/fd/5: incorrect passphrase supplied to decrypt private key\r\n",
             "could not load the selected private key"),
            (b"deploy@192.0.2.10: Permission denied (publickey).\r\n", "Public-key authentication failed"),
            (b"ssh: connect to host 192.0.2.10 port 22: Connection refused\r\n", "refused the TCP connection"),
            (b"ssh: connect to host 192.0.2.10 port 22: Connection timed out\r\n", "connection timed out"),
            (b"kex_exchange_identification: read: Connection reset by peer\r\n", "closed during SSH startup"),
            (b"unrecognized output", "OpenSSH exited before the connection was ready"),
        ):
            with self.subTest(reason=reason), SSHControlSession() as connection:
                popen.reset_mock()

                def fail(_command, *, stderr, **_kwargs):
                    self.assertFalse(os.get_blocking(stderr))
                    os.write(stderr, diagnostic + b"\x1b[31mprivate diagnostic data\n")
                    return popen.return_value

                popen.side_effect = fail
                with self.assertRaisesRegex(SSHControlError, reason) as caught:
                    connection.command(self.options, self.destination, deadline=time.monotonic() + 1)
                self.assertIn(self.destination, str(caught.exception))
                self.assertNotIn("private diagnostic data", str(caught.exception))
                self.assertNotIn("\x1b", str(caught.exception))
                directory = Path(popen.call_args.args[0][8]).parent
                self.assertFalse(directory.exists())
                for fd in (connection._stderr_fd, popen.call_args.kwargs["stderr"]):
                    with self.assertRaises(OSError):
                        os.fstat(fd)
                with self.assertRaisesRegex(ValueError, "connection scope is closed"):
                    connection.command(self.options, self.destination, deadline=time.monotonic() + 1)
                popen.assert_called_once()

    @patch("lib.ssh_control_session.subprocess.Popen")
    def test_master_startup_deadline_applies_while_diagnostics_pipe_is_open(self, popen):
        master = popen.return_value
        master.poll.return_value = None

        def start(_command, *, stderr, **_kwargs):
            # Keep a writer open even after the parent has handed it off.
            writer = os.dup(stderr)
            self.addCleanup(os.close, writer)
            return master

        popen.side_effect = start
        with SSHControlSession() as connection:
            with self.assertRaisesRegex(SSHControlError, "connection timed out"):
                connection.command(self.options, self.destination, deadline=time.monotonic())
        popen.assert_called_once()
        master.terminate.assert_called_once()

    @patch("lib.ssh_control_session.stat.S_ISSOCK", return_value=True)
    @patch("lib.ssh_control_session.subprocess.Popen")
    @patch("lib.ssh_control_session.subprocess.run")
    def test_master_prefers_a_working_private_key(self, run, popen, _is_socket):
        run.return_value = subprocess.CompletedProcess([], 0, f"{self.selected_key} comment\n".encode(), b"")

        def start(command, *, env, **_kwargs):
            identity = Path(command[command.index("-i") + 1])
            self.assertEqual(os.readlink(identity), "/selected/identity")
            self.assertEqual(identity.with_suffix(".pub").read_text(), self.selected_key + "\n")
            self.assertIn(f"UserKnownHostsFile={identity.parent / 'known_hosts'}", command)
            self.assertEqual(os.readlink(identity.parent / "known_hosts"), "/selected/workspace name/known_hosts")
            self.assertIn("IdentityAgent=none", command)
            self.assertNotIn("SSH_AUTH_SOCK", env)
            Path(command[command.index("-S", 6) + 1]).touch()
            return popen.return_value

        popen.side_effect = start
        popen.return_value.poll.return_value = None
        with patch.dict(os.environ, {"SSH_AUTH_SOCK": "/an/agent"}), \
             SSHControlSession(enrolled_public_key=self.selected_key) as connection:
            command = connection.command(self.selected_options, self.destination, deadline=time.monotonic() + 1)
            directory = Path(command[2]).parent
            self.assertEqual(command[command.index("-i") + 1], str(directory / "identity"))
            self.assertIn(f"UserKnownHostsFile={directory / 'known_hosts'}", command)
            self.assertIn("IdentityAgent=none", command)
        run.assert_called_once()
        self.assertEqual(run.call_args.args[0], ["/usr/bin/ssh-keygen", "-y", "-P", "", "-f", "/selected/identity"])

    @patch("lib.ssh_control_session.subprocess.Popen")
    @patch("lib.ssh_control_session.subprocess.run")
    def test_encrypted_key_uses_only_the_matching_agent_identity(self, run, popen):
        def start(command, *, env, stderr, **_kwargs):
            identity = Path(command[command.index("-i") + 1])
            self.assertEqual(identity.read_text(), self.selected_key + "\n")
            self.assertEqual(identity.parent.stat().st_mode & 0o777, 0o700)
            self.assertNotIn("/selected/identity", command)
            self.assertEqual(env["SSH_AUTH_SOCK"], str(agent_link))
            for option in ("IdentityFile=none", "IdentitiesOnly=yes", "IdentityAgent=SSH_AUTH_SOCK", "ForwardAgent=no"):
                self.assertIn(option, command)
            os.write(stderr, b"Permission denied (publickey).\n")
            return popen.return_value

        popen.side_effect = start
        popen.return_value.poll.return_value = 255
        run.side_effect = [
            subprocess.CompletedProcess([], 255, b"", self.encrypted),
            subprocess.CompletedProcess([], 0, f"{self.other_key} unrelated\n{self.selected_key} matching\n".encode()),
        ]
        with tempfile.TemporaryDirectory(dir="/tmp") as directory, socket.socket(socket.AF_UNIX) as server:
            server.bind(str(Path(directory) / "agent"))
            agent_link = Path(directory) / "session-agent"
            agent_link.symlink_to("agent")
            with patch.dict(os.environ, {"SSH_AUTH_SOCK": str(agent_link)}), \
                 SSHControlSession(enrolled_public_key=self.selected_key) as connection:
                with self.assertRaisesRegex(SSHControlError, "Public-key authentication failed"):
                    connection.command(self.selected_options, self.destination, deadline=time.monotonic() + 1)
        self.assertEqual(run.call_count, 2)
        self.assertEqual(run.call_args.args[0], ["/usr/bin/ssh-add", "-L"])
        popen.assert_called_once()

    @patch("lib.ssh_control_session.subprocess.Popen")
    @patch("lib.ssh_control_session.subprocess.run")
    def test_unusable_enrolled_key_fails_before_starting_ssh(self, run, popen):
        with tempfile.TemporaryDirectory(dir="/tmp") as directory, socket.socket(socket.AF_UNIX) as server:
            agent_socket = str(Path(directory) / "agent")
            server.bind(agent_socket)
            for keygen, reason, probes in (
                (subprocess.CompletedProcess([], 0, self.other_key.encode(), b""), "does not match", 1),
                (subprocess.CompletedProcess([], 255, b"", b"private diagnostic"), "could not read", 1),
                (subprocess.CompletedProcess([], 255, b"", self.encrypted), "requires a passphrase", 2),
            ):
                with self.subTest(reason=reason), patch.dict(os.environ, {"SSH_AUTH_SOCK": agent_socket}), \
                     SSHControlSession(enrolled_public_key=self.selected_key) as connection:
                    run.reset_mock()
                    run.side_effect = [keygen, subprocess.CompletedProcess([], 0, self.other_key.encode())]
                    with self.assertRaisesRegex(SSHControlError, reason) as caught:
                        connection.command(self.selected_options, self.destination, deadline=time.monotonic() + 1)
                    self.assertIn(self.destination, str(caught.exception))
                    self.assertNotIn("private diagnostic", str(caught.exception))
                    self.assertEqual(run.call_count, probes)
        popen.assert_not_called()

    @patch("lib.ssh_control_session.subprocess.Popen")
    def test_typed_clients_propagate_connection_diagnostic_before_request_start(self, popen):
        def fail(_command, *, stderr, **_kwargs):
            os.write(stderr, b"Permission denied (publickey).\r\n")
            return popen.return_value

        popen.side_effect = fail
        popen.return_value.poll.return_value = 255
        with tempfile.TemporaryDirectory() as directory:
            identity, pins = (Path(directory) / name for name in ("identity", "known_hosts"))
            identity.touch(mode=0o600)
            pins.touch(mode=0o600)
            options = dict(host="192.0.2.10", username="deploy", port=22, identity_file=identity,
                           known_hosts_file=pins, timeout=1, reuse_connection=True)
            for client_type, error, probe in (
                (BuildHostClient, BuildHostConnectionError, lambda client: client.capabilities()),
                (BuildTargetClient, TargetConnectionError, lambda client: client.cancel("a" * 32)),
            ):
                with self.subTest(client=client_type), client_type(**options) as client:
                    popen.reset_mock()
                    with self.assertRaisesRegex(error, "Public-key authentication failed") as caught:
                        probe(client)
                    self.assertFalse(caught.exception.transport_started)
                    popen.assert_called_once()

    @patch("lib.ssh_control_session.SSHControlSession._start", autospec=True)
    def test_lost_master_fails_without_reconnecting(self, start):
        master = Mock()
        master.poll.side_effect = [None, 255, 255]
        start.side_effect = lambda connection, *_: setattr(connection, "_process", master)
        with SSHControlSession() as connection:
            connection.command(self.options, self.destination, deadline=time.monotonic() + 1)
            with self.assertRaisesRegex(ValueError, "closed during setup"):
                connection.command(self.options, self.destination, deadline=time.monotonic() + 1)
        start.assert_called_once()

    @patch("lib.ssh_control_session.SSHControlSession.command")
    def test_root_scope_matches_only_its_pinned_endpoint_and_root_user(self, reuse):
        host = "192.0.2.10"
        endpoint = {"identity_file": "/identity", "known_hosts_path": "/trust", "port": 22}
        reuse.side_effect = lambda options, destination, **_: [*options, destination]
        with reuse_strict_root_connection(host, **endpoint):
            with strict_ssh_transport(host, **(endpoint | {"port": 2200})):
                build_ssh_command(host, "root")
            with strict_ssh_transport(host, **endpoint):
                build_ssh_command(host, "deploy")
                reuse.assert_not_called()
                build_ssh_command(host, "root", control_path="/unrelated/socket")
        with strict_ssh_transport(host, **endpoint):
            build_ssh_command(host, "root")
        reuse.assert_called_once()
        options, destination = reuse.call_args.args
        self.assertEqual(destination, f"root@{host}")
        self.assertIn("ControlPath=none", options)
        self.assertIn("StrictHostKeyChecking=yes", options)
        self.assertNotIn("ControlPath=/unrelated/socket", options)

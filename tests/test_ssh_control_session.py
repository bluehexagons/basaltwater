"""Tests for scoped SSH connection reuse and failure handling."""

from __future__ import annotations

from pathlib import Path
import subprocess
import time
import unittest
from unittest.mock import Mock, patch

from lib.ssh_control_session import SSHControlSession
from lib.ssh_utils import build_ssh_command, reuse_strict_root_connection, strict_ssh_transport


class TestSSHControlSession(unittest.TestCase):
    options = ["/usr/bin/ssh", "-F", "/dev/null", "-o", "StrictHostKeyChecking=yes",
               "-o", "ProxyCommand=none", "-o", "ControlPath=none"]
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
    def test_failed_authentication_removes_private_socket_directory(self, popen):
        popen.return_value.poll.return_value = 255
        with SSHControlSession() as connection:
            with self.assertRaisesRegex(ValueError, "Could not open a verified SSH connection"):
                connection.command(self.options, self.destination, deadline=time.monotonic() + 1)
            directory = Path(popen.call_args.args[0][8]).parent
            self.assertFalse(directory.exists())
            with self.assertRaisesRegex(ValueError, "connection scope is closed"):
                connection.command(self.options, self.destination, deadline=time.monotonic() + 1)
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

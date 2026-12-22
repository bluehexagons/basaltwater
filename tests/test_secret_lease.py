"""Tests for the filter that lets one thread use an SSH key without seeing it."""

from __future__ import annotations

import os
import shutil
import socket
import struct
import subprocess
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from common.service_tools import privilege_broker
from common.service_tools.secret_lease import FAILURE, MAX_AGENT_MESSAGE, SESSION_BIND, accepts, permitted, serve, wait_for_agent
from lib.process_holder import identify


def message(kind: int, body: bytes = b"") -> bytes:
    return struct.pack(">IB", len(body) + 1, kind) + body


def string(value: bytes) -> bytes:
    return struct.pack(">I", len(value)) + value


class FilterTests(unittest.TestCase):
    def test_only_listing_signing_and_session_binding_pass(self):
        for allowed in (message(11), message(13, b"request"), message(27, string(SESSION_BIND) + b"data")):
            with self.subTest(message=allowed):
                self.assertTrue(permitted(allowed))
        refused = [message(kind) for kind in range(256) if kind not in {11, 13, 27}]
        refused += [message(11, b"x"), message(27), message(27, b"\0\0"), message(27, string(b"query")),
                    message(27, string(SESSION_BIND + b"x")), message(27, struct.pack(">I", 2 ** 32 - 1) + SESSION_BIND)]
        for value in refused:
            with self.subTest(message=value):
                self.assertFalse(permitted(value))

    def test_only_descendants_of_the_holder_connect(self):
        here, there = socket.socketpair()
        self.addCleanup(here.close)
        self.addCleanup(there.close)
        holder = identify(os.getpid()).process
        self.assertTrue(accepts(here, os.getuid(), holder))
        self.assertFalse(accepts(here, os.getuid() + 1, holder))
        self.assertFalse(accepts(here, os.getuid(), "process:00000000:1:1"))

    def relay(self, agent_path: str) -> socket.socket:
        client, filtered = socket.socketpair()
        self.addCleanup(client.close)
        client.settimeout(5)

        def run():
            try:
                serve(filtered, agent_path)
            except ValueError:
                pass

        thread = threading.Thread(target=run)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(client.close)
        return client

    def test_refused_messages_never_reach_the_agent(self):
        with tempfile.TemporaryDirectory() as directory, socket.socket(socket.AF_UNIX) as listener:
            path = os.path.join(directory, "agent.sock")
            listener.bind(path)
            listener.listen(1)
            client = self.relay(path)
            agent, _address = listener.accept()
            with agent:
                agent.settimeout(5)
                client.sendall(message(19) + message(11))
                self.assertEqual(client.recv(64), FAILURE)
                self.assertEqual(agent.recv(64), message(11))
                agent.sendall(message(12, b"\0\0\0\0"))
                self.assertEqual(client.recv(64), message(12, b"\0\0\0\0"))
                client.sendall(struct.pack(">I", MAX_AGENT_MESSAGE + 1))
                self.assertEqual(agent.recv(64), b"")

    @unittest.skipUnless(shutil.which("ssh-agent") and shutil.which("ssh-keygen"), "OpenSSH is not installed")
    def test_a_real_agent_signs_but_keeps_its_keys(self):
        with tempfile.TemporaryDirectory() as directory:
            private, public = os.path.join(directory, "private.sock"), os.path.join(directory, "public.sock")
            key, data = os.path.join(directory, "key"), os.path.join(directory, "data")
            quiet = {"check": True, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL, "timeout": 10}
            subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", key], **quiet)
            with open(data, "wb") as stream:
                stream.write(b"example")
            with subprocess.Popen(["ssh-agent", "-D", "-a", private], stdout=subprocess.DEVNULL) as agent, \
                    socket.socket(socket.AF_UNIX) as listener:
                try:
                    listener.bind(public)
                    listener.listen(4)

                    def accept():
                        while True:
                            try:
                                client, _address = listener.accept()
                            except OSError:
                                return
                            threading.Thread(target=serve, args=(client, private), daemon=True).start()

                    threading.Thread(target=accept, daemon=True).start()
                    wait_for_agent(private)
                    subprocess.run(["ssh-add", "-q", key], env={**os.environ, "SSH_AUTH_SOCK": private}, **quiet)
                    os.unlink(key)
                    environment = {**os.environ, "SSH_AUTH_SOCK": public}
                    subprocess.run(["ssh-keygen", "-Y", "sign", "-n", "example", "-f", key + ".pub", data], env=environment, **quiet)
                    self.assertTrue(os.path.exists(data + ".sig"))
                    for arguments in (["-D"], ["-d", key + ".pub"], ["-x"]):
                        with self.subTest(arguments=arguments), self.assertRaises(subprocess.CalledProcessError):
                            subprocess.run(["ssh-add", *arguments], env={**environment, "SSH_ASKPASS": "/bin/true",
                                                                         "SSH_ASKPASS_REQUIRE": "force"}, **quiet)
                    subprocess.run(["ssh-add", "-T", key + ".pub"], env=environment, **quiet)
                finally:
                    agent.terminate()
                    listener.shutdown(socket.SHUT_RDWR)


class CallerTests(unittest.TestCase):
    def holder(self, connection):
        return privilege_broker.Handler.holder(SimpleNamespace(request=connection))

    def test_the_caller_is_identified_from_its_connection(self):
        here, there = socket.socketpair()
        with here, there:
            self.assertEqual(self.holder(here), identify(os.getpid()))

    def test_an_exited_or_unreadable_caller_has_no_identity(self):
        here, there = socket.socketpair()
        with here, there:
            with patch.object(privilege_broker, "identify", side_effect=OSError("gone")):
                self.assertIsNone(self.holder(here))
            with patch.object(privilege_broker.signal, "pidfd_send_signal", side_effect=ProcessLookupError()):
                self.assertIsNone(self.holder(here))


if __name__ == "__main__":
    unittest.main()

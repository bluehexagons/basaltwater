#!/usr/bin/env python3
"""Serve one SSH key to one thread for a limited time, without revealing it.

Runs as its own transient unprivileged account. ssh-agent holds the key and
answers only this account. The filter in front of it accepts connections from
descendants of one process and forwards only listing, signing and the messages
that bind a signature to an SSH session.
"""

from __future__ import annotations

import argparse
import os
import signal
import socket
import struct
import subprocess
import sys
import threading
import time

if __name__ == "__main__" and not __package__:
    sys.path.insert(0, "/opt/basaltwater")

from lib.process_holder import descends_from, is_running

FAILURE = b"\0\0\0\x01\x05"
REQUEST_IDENTITIES, SIGN_REQUEST, EXTENSION = 11, 13, 27
SESSION_BIND = b"session-bind@openssh.com"
MAX_AGENT_MESSAGE = 256 * 1024
MAX_CONNECTIONS = 8


def read_exact(connection: socket.socket, size: int) -> bytes | None:
    data = bytearray()
    while len(data) < size:
        # Sockets with a timeout can return part of a message.
        chunk = connection.recv(size - len(data))
        if not chunk:
            return None
        data += chunk
    return bytes(data)


def read_message(connection: socket.socket) -> bytes | None:
    """Read one length-prefixed agent message, or None when the peer closed."""
    header = read_exact(connection, 4)
    if header is None:
        return None
    length, = struct.unpack(">I", header)
    if not 1 <= length <= MAX_AGENT_MESSAGE:
        raise ValueError("Invalid agent message")
    body = read_exact(connection, length)
    return None if body is None else header + body


def permitted(message: bytes) -> bool:
    """Allow listing, signing and session binding. Everything else could change or export keys."""
    kind = message[4]
    if kind == EXTENSION:
        return message[5:].startswith(struct.pack(">I", len(SESSION_BIND)) + SESSION_BIND)
    return kind == REQUEST_IDENTITIES and len(message) == 5 or kind == SIGN_REQUEST


def serve(client: socket.socket, agent_path: str) -> None:
    """Relay one client over its own agent connection, which session binding needs."""
    client.settimeout(600)
    with client, socket.socket(socket.AF_UNIX) as agent:
        agent.settimeout(30)
        agent.connect(agent_path)
        while (message := read_message(client)) is not None:
            if not permitted(message):
                client.sendall(FAILURE)
                continue
            agent.sendall(message)
            reply = read_message(agent)
            if reply is None:
                return
            client.sendall(reply)


def accepts(client: socket.socket, uid: int, process: str) -> bool:
    peer, peer_uid, _gid = struct.unpack("3i", client.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
    try:
        return peer_uid == uid and descends_from(peer, process)
    except (OSError, ValueError):
        return False


def notify(message: str) -> None:
    if path := os.environ.get("NOTIFY_SOCKET"):
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as connection:
            connection.connect("\0" + path[1:] if path.startswith("@") else path)
            connection.sendall(message.encode())


def wait_for_agent(path: str) -> None:
    """The socket's file appears slightly before it accepts connections."""
    for _ in range(100):
        with socket.socket(socket.AF_UNIX) as connection:
            if connection.connect_ex(path) == 0:
                return
        time.sleep(0.05)
    raise TimeoutError("ssh-agent did not start")


def load_key(agent_path: str, key: str, seconds: int) -> None:
    wait_for_agent(agent_path)
    with open(key, "rb") as source:
        subprocess.run(["/usr/bin/ssh-add", "-q", "-t", str(seconds), "-"], stdin=source, check=True, timeout=10,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       env={"PATH": "/usr/bin:/bin", "SSH_AUTH_SOCK": agent_path, "SSH_ASKPASS_REQUIRE": "never"})


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--uid", type=int, required=True)
    parser.add_argument("--process", required=True)
    parser.add_argument("--seconds", type=int, required=True)
    arguments = parser.parse_args()
    os.umask(0o077)
    runtime = os.environ["RUNTIME_DIRECTORY"]
    private = os.path.join(runtime, "private")
    os.mkdir(private, 0o700)
    agent_path, public_path = os.path.join(private, "agent.sock"), os.path.join(runtime, "agent.sock")
    deadline = time.monotonic() + arguments.seconds
    agent = subprocess.Popen(["/usr/bin/ssh-agent", "-D", "-a", agent_path], stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    slots = threading.BoundedSemaphore(MAX_CONNECTIONS)

    def handle(client: socket.socket) -> None:
        try:
            serve(client, agent_path)
        except (OSError, ValueError, struct.error):
            pass
        finally:
            slots.release()

    try:
        load_key(agent_path, os.path.join(os.environ["CREDENTIALS_DIRECTORY"], "key"), arguments.seconds)
        with socket.socket(socket.AF_UNIX) as listener:
            listener.bind(public_path)
            os.chmod(public_path, 0o666)
            listener.listen(MAX_CONNECTIONS)
            listener.settimeout(2)
            notify("READY=1")
            while time.monotonic() < deadline and agent.poll() is None and is_running(arguments.process):
                try:
                    client, _address = listener.accept()
                except TimeoutError:
                    continue
                if not accepts(client, arguments.uid, arguments.process) or not slots.acquire(blocking=False):
                    client.close()
                    continue
                threading.Thread(target=handle, args=(client,), daemon=True).start()
    finally:
        agent.kill()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

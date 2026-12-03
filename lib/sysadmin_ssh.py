"""SSH session convenience wrapper using saved config."""

from __future__ import annotations

import os
import shlex
import sys
from typing import Optional

from lib.cache import load_setup_command
from lib.ssh_utils import build_ssh_command
from lib.sysadmin_process import run_command


_HYBRID_KEY_EXCHANGES = (
    "mlkem768x25519-sha256",
    "sntrup761x25519-sha512",
    "sntrup761x25519-sha512@openssh.com",
)


def run_ssh(
    host: str,
    username: Optional[str] = None,
    ssh_key: Optional[str] = None,
    port: Optional[int] = None,
    remote_command: Optional[list[str]] = None,
    *,
    require_post_quantum: bool = False,
) -> int:
    config = load_setup_command(host)
    if config:
        if not username:
            username = config.username
        if not ssh_key:
            ssh_key = config.ssh_key
        if port is None:
            port = getattr(config, "port", None)

    username = username or "root"

    cmd = build_ssh_command(
        host,
        username,
        ssh_key,
        port=port,
        batch_mode=False,
        connect_timeout=30,
        server_alive_interval=30,
    )

    if require_post_quantum:
        try:
            supported = run_command([cmd[0], "-Q", "kex"], capture_output=True, timeout=5)
        except OSError:
            print("Error: could not query the local OpenSSH client", file=sys.stderr)
            return 1
        if supported.returncode != 0:
            print("Error: could not query the local OpenSSH client's key exchanges", file=sys.stderr)
            return 1
        available = set(supported.stdout.splitlines())
        hybrid = [algorithm for algorithm in _HYBRID_KEY_EXCHANGES if algorithm in available]
        if not hybrid:
            print("Error: this SSH client offers no supported hybrid key exchange; update OpenSSH", file=sys.stderr)
            return 1

        # A reused session may have negotiated a different key exchange.
        options = [
            "-o", f"KexAlgorithms={','.join(hybrid)}",
            "-o", "ControlMaster=no", "-o", "ControlPath=none", "-o", "ControlPersist=no",
            "-o", "IgnoreUnknown=GSSAPIKeyExchange", "-o", "GSSAPIKeyExchange=no",
        ]
    else:
        options = ["-o", "ControlMaster=auto", "-o", "ControlPersist=60s"]

    cmd[1:1] = options
    cmd.insert(-1, "--")

    if remote_command:
        cmd.append(shlex.join(remote_command))

    os.execvp(cmd[0], cmd)
    # execvp replaces the process; this line is never reached
    return 0  # pragma: no cover

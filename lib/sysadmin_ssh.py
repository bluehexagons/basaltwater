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

    cmd.insert(-1, "--")
    if remote_command:
        cmd.append(shlex.join(remote_command))

    if require_post_quantum:
        # A reused session may have negotiated a different key exchange.
        cmd[1:1] = [
            "-o", "ControlMaster=no", "-o", "ControlPath=none", "-o", "ControlPersist=no",
        ]
        try:
            effective = run_command([cmd[0], "-G", *cmd[1:]], capture_output=True, timeout=5)
        except OSError:
            print("Error: could not read the effective OpenSSH configuration", file=sys.stderr)
            return 1
        if effective.returncode != 0:
            print("Error: could not read the effective OpenSSH configuration", file=sys.stderr)
            return 1
        settings = dict(line.split(" ", 1) for line in effective.stdout.splitlines() if " " in line)
        # Keep the invocation's effective allowlist and preference order.
        allowed = settings.get("kexalgorithms", "").split(",")
        hybrid = [algorithm for algorithm in allowed if algorithm in _HYBRID_KEY_EXCHANGES]
        if not hybrid:
            print("Error: this host's effective SSH configuration permits no hybrid key exchange", file=sys.stderr)
            return 1
        # Some distributions add GSSAPI as a separate key exchange option.
        if "gssapikeyexchange" in settings:
            cmd[1:1] = ["-o", "GSSAPIKeyExchange=no"]
        cmd[1:1] = ["-o", f"KexAlgorithms={','.join(hybrid)}"]
    else:
        cmd[1:1] = ["-o", "ControlMaster=auto", "-o", "ControlPersist=60s"]

    os.execvp(cmd[0], cmd)
    # execvp replaces the process; this line is never reached
    return 0  # pragma: no cover

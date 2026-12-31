#!/usr/bin/env python3
"""Renew the VM-local web leaf and confirm it on the live HTTPS listeners."""

from __future__ import annotations

import argparse
from contextlib import ExitStack
import os
from pathlib import Path
import shutil
import socket
import ssl
import stat
import sys
import tempfile
import time

if __name__ == "__main__" and not __package__:
    sys.path.insert(0, "/opt/basaltwater")

from common import godot_web_steps as web
from common.service_tools import basaltwater_web as gateway
from common.web_certificate_steps import managed_https_ports
from lib.atomic_io import _fsync_directory, exchange_paths, read_regular_file
from lib.machine_state import PERSISTENT_STATE_DIR
from lib.maintenance_lock import maintenance_lock
from lib.nginx_config import certificate_key_matches
from lib.operation_state import OperationStateStore
from lib.remote_utils import run


def _check_pki(directory: Path) -> None:
    """Only swap the private, exclusively managed four-file directory."""
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise RuntimeError("Unsafe internal web certificate directory")
    if set(os.listdir(directory)) != {"ca.crt", "ca.key", "server.crt", "server.key"}:
        raise RuntimeError("Incomplete or unexpected internal web certificate files")
    for path in directory.iterdir():
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022:
            raise RuntimeError(f"Unsafe internal web certificate file {path.name}")


def _verify_issuer(cert: str, *, allow_expired: bool = False) -> None:
    # A machine may have been offline past expiry. Only copy SANs from a
    # leaf signed by our existing CA. Always check dates on the candidate.
    run(["openssl", "verify", "-purpose", "sslserver", "-verify_hostname", "localhost",
         "-no-CApath", "-no-CAstore", "-CAfile", web.GODOT_WEB_CA_CERT,
         *(["-no_check_time"] if allow_expired else []), cert], capture_output=True)


def _serving(ports: list[int]) -> bool:
    expected = ssl.PEM_cert_to_DER_cert(read_regular_file(web.GODOT_WEB_CERT, max_bytes=65536).decode("ascii"))
    context = ssl.create_default_context(cafile=web.GODOT_WEB_CA_CERT)
    for port in ports:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=2) as raw:
                with context.wrap_socket(raw, server_hostname="localhost") as tls:
                    if tls.getpeercert(binary_form=True) != expected:
                        return False
        except OSError:
            return False
    return True


def _reload() -> None:
    run(["nginx", "-t"], timeout=15)
    run(["systemctl", "reload", "nginx"], timeout=30)


def _activate(ports: list[int]) -> None:
    _reload()
    deadline = time.monotonic() + 15
    while not _serving(ports):
        if time.monotonic() >= deadline:
            raise RuntimeError("Nginx did not serve the expected certificate on all managed HTTPS listeners")
        time.sleep(0.25)


def _renew(ports: list[int]) -> str:
    directory = Path(web.GODOT_WEB_PKI_DIR)
    _check_pki(directory)
    _verify_issuer(web.GODOT_WEB_CERT, allow_expired=True)
    if web._certificate_is_usable(web.GODOT_WEB_CERT, web.GODOT_WEB_KEY, []):
        _verify_issuer(web.GODOT_WEB_CERT)
        if _serving(ports):
            return "Internal HTTPS certificate is current"
        # Recover a missed reload, including interruption just after the swap.
        _activate(ports)
        return "Reloaded the current internal HTTPS certificate"

    if not certificate_key_matches(web.GODOT_WEB_CA_CERT, web.GODOT_WEB_CA_KEY):
        raise RuntimeError("Internal web CA key does not match the existing issuer")
    result = run(["openssl", "x509", "-in", web.GODOT_WEB_CERT, "-noout", "-ext", "subjectAltName"],
                 capture_output=True)
    identities = web.validate_web_identities(sorted(web._parse_openssl_san_identities(result.stdout)))
    staged = tempfile.mkdtemp(prefix=".web-renewal-", dir=directory.parent)
    swapped = False
    try:
        # Keep the original CA files and publish both leaf files in one rename.
        for name in ("ca.key", "ca.crt"):
            os.link(directory / name, os.path.join(staged, name))
        web._issue_local_server_certificate(identities, staged)
        cert, key = os.path.join(staged, "server.crt"), os.path.join(staged, "server.key")
        _verify_issuer(cert)
        if not web._certificate_is_usable(cert, key, identities):
            raise RuntimeError("The staged internal HTTPS certificate failed validation")
        if not exchange_paths(staged, str(directory)):
            raise RuntimeError("The filesystem cannot atomically exchange certificate directories")
        swapped = True
        try:
            _fsync_directory(str(directory.parent))
            _activate(ports)
        except Exception:
            if not exchange_paths(staged, str(directory)):
                raise RuntimeError(f"Could not restore the previous certificate pair from {staged}")
            swapped = False
            _fsync_directory(str(directory.parent))
            _reload()
            raise
        swapped = False
        return "Renewed and verified the internal HTTPS certificate"
    finally:
        # Preserve the last working pair for recovery if the rollback itself failed.
        if not swapped:
            shutil.rmtree(staged)


def renew() -> str:
    """Serialize with setup, updates, gateway changes and deployment reloads."""
    with ExitStack() as stack:
        if not stack.enter_context(maintenance_lock(build_slot=False)):
            raise RuntimeError("Setup or maintenance is busy, retrying later")
        setup = OperationStateStore(os.path.join(PERSISTENT_STATE_DIR, "setup-operation.json"))
        stack.enter_context(setup.ownership())
        if setup.load() is not None:
            raise RuntimeError("Setup is incomplete, deferring certificate renewal")
        if os.path.isdir(os.path.dirname(gateway.MUTATION_LOCK_FILE)):
            stack.enter_context(gateway._gateway_lock(timeout=15))
        ports = managed_https_ports()
        if not ports:
            return "No enabled VM-local HTTPS listeners"
        nginx = OperationStateStore("/etc/nginx/.basaltwater-nginx-operation.json")
        stack.enter_context(nginx.ownership())
        if nginx.load() is not None:
            raise RuntimeError("Nginx reconciliation is incomplete, deferring certificate renewal")
        return _renew(ports)


def main(argv: list[str] | None = None) -> int:
    argparse.ArgumentParser(description=__doc__).parse_args(argv)
    try:
        print(renew())
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"Internal HTTPS renewal failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

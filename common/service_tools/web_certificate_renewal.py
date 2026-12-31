#!/usr/bin/env python3
"""Renew the VM-local web leaf and confirm it on the live HTTPS listeners."""

from __future__ import annotations

import argparse
from contextlib import ExitStack
import os
import socket
import ssl
import sys
import time

if __name__ == "__main__" and not __package__:
    sys.path.insert(0, "/opt/basaltwater")

from common import godot_web_steps as web
from common.service_tools import basaltwater_web as gateway
from common.web_certificate_steps import managed_https_ports
from lib.atomic_io import create_file_durable, read_regular_file
from lib.machine_state import PERSISTENT_STATE_DIR
from lib.maintenance_lock import maintenance_lock
from lib.nginx_config import certificate_key_matches
from lib.operation_state import OperationStateStore
from lib.remote_utils import run
from lib.setup_directories import directory_fd


def _check_ca_download() -> None:
    """Restore a missing public download only from the already installed CA."""
    ca = read_regular_file(web.GODOT_WEB_CA_CERT, max_bytes=65536)
    parent, filename = os.path.split(web.GODOT_WEB_CA_DOWNLOAD)
    with directory_fd(parent) as directory:
        try:
            published = read_regular_file(filename, dir_fd=directory, max_bytes=65536)
        except FileNotFoundError:
            info = os.fstat(directory)
            if info.st_uid != os.geteuid() or info.st_mode & 0o022:
                raise RuntimeError("Unsafe internal web CA download directory")
            trusted = read_regular_file(web.GODOT_WEB_TRUST_CERT, max_bytes=65536)
            der = ssl.PEM_cert_to_DER_cert(ca.decode("ascii"))
            if ca != trusted or ca != ssl.DER_cert_to_PEM_cert(der).encode("ascii"):
                raise RuntimeError("Cannot confirm the installed internal web CA for publication")
            run(["openssl", "verify", "-check_ss_sig", "-trusted", web.GODOT_WEB_CA_CERT,
                 web.GODOT_WEB_CA_CERT], capture_output=True)
            create_file_durable(filename, ca, dir_fd=directory, mode=0o644)
            print("Restored the existing public CA download")
        else:
            if published != ca:
                raise RuntimeError("The public CA download differs from the internal web issuer")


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
    web._check_local_pki(require_leaf=True)
    _verify_issuer(web.GODOT_WEB_CERT, allow_expired=True)
    _check_ca_download()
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
    # Without the old key Nginx can only keep serving from memory on rollback.
    web._publish_local_server_certificate(
        identities, activate=lambda: _activate(ports),
        restore=_reload if os.path.isfile(web.GODOT_WEB_KEY) else None,
    )
    return "Renewed and verified the internal HTTPS certificate"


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

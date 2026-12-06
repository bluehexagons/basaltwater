"""Direct HTTP requests and loopback readiness checks."""

from __future__ import annotations

import http.client
import ipaddress
import json
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def open_loopback(request: str | urllib.request.Request, *, timeout: float):
    url = request if isinstance(request, str) else request.full_url
    parsed = urllib.parse.urlsplit(url)
    if (
        parsed.scheme not in ("http", "https")
        or parsed.username is not None
        or parsed.password is not None
        or not ipaddress.ip_address(parsed.hostname or "").is_loopback
    ):
        raise ValueError("Readiness URL must use a literal loopback address")
    return open_direct(request, timeout=timeout)


def open_direct(request: str | urllib.request.Request, *, timeout: float):
    """Open a URL with normal certificate verification, no proxy and no redirects."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    return opener.open(request, timeout=timeout)


def read_loopback_json(host: str, port: int, path: str, *, timeout: float, max_bytes: int) -> object:
    """Read a bounded local HTTP response without proxying or following redirects."""
    if not ipaddress.ip_address(host).is_loopback:
        raise ValueError("Probe requires a literal loopback address")
    connection = http.client.HTTPConnection(host, port, timeout=timeout)
    deadline = None
    started = time.monotonic()
    try:
        connection.connect()
        transport = connection.sock
        remaining = timeout - (time.monotonic() - started)
        if transport is None or remaining <= 0:
            return None

        def interrupt() -> None:
            try:
                transport.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

        # A socket timeout by itself does not bound a slow stream of bytes.
        deadline = threading.Timer(remaining, interrupt)
        deadline.daemon = True
        deadline.start()
        connection.request("GET", path)
        response = connection.getresponse()
        if response.status != 200:
            return None
        body = response.read(max_bytes + 1)
        return json.loads(body) if len(body) <= max_bytes else None
    except (OSError, UnicodeError, http.client.HTTPException, json.JSONDecodeError, RecursionError):
        return None
    finally:
        if deadline is not None:
            deadline.cancel()
        connection.close()


def http_status_is_healthy(status: int, headers: dict[str, str]) -> bool:
    """Allow a valid authentication challenge as evidence of a live server."""
    return status < 400 or (status == 401 and bool(headers.get("www-authenticate", "").strip()))


def http_transport_issue(error: Exception) -> str:
    if isinstance(error, RuntimeError) and error.__cause__ is not None:
        error = error.__cause__
    if isinstance(error, urllib.error.URLError):
        error = error.reason
    if isinstance(error, ssl.SSLCertVerificationError):
        return "certificate_untrusted"
    if isinstance(error, TimeoutError):
        return "timeout"
    if isinstance(error, ConnectionRefusedError):
        return "connection_refused"
    return "transport_failure"


def has_corp_isolation_headers(headers: dict[str, str]) -> bool:
    return (
        headers.get("cross-origin-opener-policy") == "same-origin"
        and headers.get("cross-origin-embedder-policy") == "require-corp"
    )

"""Probe a local development server and describe its T3 navigation target."""

from __future__ import annotations

import argparse
from importlib import import_module
from typing import TYPE_CHECKING, Any

from lib.tool_results import add_json_option, failure, write_result
from lib.validation import validate_network_ip, validate_network_port, validate_no_control_characters, validate_positive_integer

if TYPE_CHECKING:
    import http
    import socket
    import ssl


def __getattr__(name: str) -> Any:
    if name == "http":
        module = import_module("http")
        import_module("http.client")
        globals()[name] = module
        return module
    if name in ("socket", "ssl"):
        module = import_module(name)
        globals()[name] = module
        return module
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _module(name: str) -> Any:
    module = globals().get(name)
    if module is not None:
        return module
    return __getattr__(name)


def add_t3_preview_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--port", type=validate_positive_integer, required=True)
    parser.add_argument("--host", help="Probe a specific loopback address (127.0.0.1 or ::1 for T3)")
    parser.add_argument("--protocol", choices=("http", "https"), help="T3 preview protocol (default: http)")
    parser.add_argument("--path", help="Preview path, with optional query and fragment (default: /)")
    parser.add_argument("--profile", choices=("general", "godot"), default="general")
    add_json_option(parser, default=True)


def preview_navigation_path(path: str) -> str:
    validate_no_control_characters(path, "Preview path")
    if not path.startswith("/") or path.startswith("//") or "\\" in path:
        raise ValueError("Preview path must start with one '/' and use no backslashes")
    from urllib.parse import quote

    return quote(path, safe="/%?:@!$&'()*+,;=-._~[]#")


def _connect_upstream(host: str, port: int, *, try_ipv6: bool) -> tuple[str, socket.socket]:
    # Match the preview tunnel's IPv4-first order and fall back on dial failure.
    socket_mod = _module("socket")
    try:
        return host, socket_mod.create_connection((host, port), timeout=3)
    except OSError as primary_error:
        if not try_ipv6:
            raise
        try:
            return "::1", socket_mod.create_connection(("::1", port), timeout=3)
        except OSError as fallback_error:
            raise primary_error from fallback_error


def _upstream_headers(transport: socket.socket, port: int, protocol: str, path: str) -> tuple[int, dict[str, str]]:
    # T3's environment-port URLs use localhost as the HTTP and TLS origin
    # even though the probe dials a literal loopback address.
    from contextlib import ExitStack, closing

    with ExitStack() as stack:
        if protocol == "https":
            transport = stack.enter_context(
                _module("ssl").create_default_context().wrap_socket(transport, server_hostname="localhost"),
            )
        http_client = _module("http").client
        connection = stack.enter_context(closing(http_client.HTTPConnection("localhost", port)))
        connection.sock = transport
        connection.request("GET", path, headers={"Host": f"localhost:{port}", "User-Agent": "basaltwater-web-preview/1"})
        with connection.getresponse() as response:
            return response.status, {key.lower(): value for key, value in response.getheaders()}


def _resolve_t3_preview(args: argparse.Namespace) -> dict[str, object]:
    host = "127.0.0.1" if args.host is None else validate_network_ip(args.host, "preview host")
    if host not in ("127.0.0.1", "::1"):
        raise ValueError("T3 environment ports use 127.0.0.1 or ::1")
    port = validate_network_port(args.port, "preview port")
    protocol = args.protocol or "http"
    path = preview_navigation_path(args.path if args.path is not None else "/")
    request_path, _, _ = path.partition("#")
    result: dict[str, object] = {
        "schema_version": 1,
        "ok": False,
        "component": "upstream",
        "navigation": None,
        "network_origin": "command_host",
        "client_device_checked": False,
        "issue": None,
        "remediation": "Start or repair the loopback server, then retry resolution.",
    }
    from lib.local_http import has_corp_isolation_headers, http_status_is_healthy, http_transport_issue

    http_client = _module("http").client
    try:
        host, transport = _connect_upstream(host, port, try_ipv6=args.host is None)
        with transport:
            status, headers = _upstream_headers(transport, port, protocol, request_path)
    except (OSError, http_client.HTTPException) as exc:
        issue = http_transport_issue(exc)
        result.update(issue=issue, error=str(exc))
        if issue == "certificate_untrusted":
            result["remediation"] = "Check the upstream certificate for localhost and trust on the T3 host."
    else:
        result["upstream_status"] = status
        if not http_status_is_healthy(status, headers):
            result.update(issue="http_error", error=f"Loopback endpoint returned {status}")
        elif args.profile == "godot" and not has_corp_isolation_headers(headers):
            result.update(
                issue="isolation_headers_missing",
                error="Loopback endpoint is missing Godot cross-origin isolation headers",
                remediation="Configure isolation headers on the dev server or use a Godot HTTPS forward.",
            )
        else:
            target: dict[str, object] = {"kind": "environment-port", "port": port}
            if args.protocol is not None:
                target["protocol"] = protocol
            if args.path is not None:
                target["path"] = path
            result.update(ok=True, navigation={"target": target}, remediation=None)
    authority = f"[{host}]" if host == "::1" else host
    result["upstream_url"] = f"{protocol}://{authority}:{port}{request_path}"
    return result


def run_t3_preview_command(args: argparse.Namespace) -> int:
    try:
        result = _resolve_t3_preview(args)
    except ValueError as exc:
        result = failure("invalid_input", str(exc), navigation=None)
    return write_result(result)

#!/usr/bin/env python3
"""Small local broker for issuing provider-native device pairing links."""

from __future__ import annotations

import argparse
import html
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import socketserver
import stat
import subprocess
import sys
import threading
import time
from http import HTTPStatus
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from common.service_tools.web_panel_templates import render_favicon


MAX_REQUEST_BYTES = 4096
MAX_PROVIDER_OUTPUT_BYTES = 128 * 1024
NONCE_TTL_SECONDS = 10 * 60
RATE_WINDOW_SECONDS = 60
RATE_LIMIT = 5
MAX_RATE_SOURCES = 1024
T3_CONNECT_GUIDANCE = (
    '<p>In the desktop app, open <strong>Settings → Sharing &amp; access</strong>. '
    'On a headless server with T3 0.1.15 or later, run '
    '<code>t3 connect --for you@example.com</code> as the service account with your verified T3 account email. '
    'On a signed-in device, open <strong>T3 Connect</strong> from the account menu and match the '
    'verification code before approving the server.</p>'
    '<p>Run <code>t3 connect request status</code> to check approval, '
    '<code>t3 connect request cancel</code> to withdraw a pending request, '
    'or <code>t3 connect status</code> to check relay access.</p>'
    '<details><summary>Sign in from the host or disable Connect</summary>'
    '<p>Use the T3 terminal or SSH. Wait for active turns before restarting the service.</p>'
    '<pre><code>t3 connect link --headless\nt3 service restart</code></pre>'
    '<p>To disable Connect, run <code>t3 connect unlink</code>, '
    'then <code>t3 service restart</code>.</p></details>'
)
_HOSTNAME_RE = re.compile(
    r"^(?=.{1,253}$)(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)*"
    r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$"
)
T3_LAN_HELP = (
    '<p>To allow browsers and apps on the VM’s private LAN, run this on the controller '
    'with the VM name and service user.</p>'
    '<pre><code>basaltw patch HOST USER --web-interface-lan</code></pre>'
    '<p>To allow selected clients instead, repeat the source option for each device.</p>'
    '<pre><code>basaltw patch HOST USER --web-interface-source CLIENT_IP</code></pre>'
)
T3_APP_PAIRING_STYLE = """
.t3-pairing-code { width:min(100%, 16rem); margin:12px 0; padding:8px; background:#fff; border-radius:8px; }
.t3-pairing-code svg { display:block; width:100%; height:auto; }
.t3-phone-link { display:none; }
@media (pointer:coarse) { .t3-phone-link { display:block; } }
.t3-phone-link a { display:block; padding:12px 14px; text-align:center; text-decoration:none;
  color:var(--panel, #fff); background:var(--accent, #155eef); border-radius:8px; }
#t3-pairing-link { display:block; box-sizing:border-box; width:100%; max-width:42rem; margin:6px 0;
  padding:8px; font:inherit; color:var(--text, #172033); background:var(--panel, #fff);
  border:1px solid var(--line, #667085); border-radius:8px; overflow-wrap:anywhere; }
"""
_PAGE_STYLE = T3_APP_PAIRING_STYLE + """
:root {
  color-scheme: light;
  font-family: ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont,
    "Segoe UI", sans-serif;
  color: #172033;
  background: #f4f7fb;
}
* { box-sizing: border-box; }
body { margin: 0; min-height: 100vh; background: #f4f7fb; }
main { width: min(100% - 2rem, 60rem); margin: 0 auto; padding: 2.5rem 0 4rem; }
.page-header { margin-bottom: 1.75rem; }
.eyebrow { margin: 0 0 .4rem; color: #52647d; font-size: .76rem;
  font-weight: 700; letter-spacing: .11em; text-transform: uppercase; }
h1, h2, h3 { color: #101828; line-height: 1.2; }
h1 { margin: 0; font-size: clamp(1.8rem, 4vw, 2.5rem); }
h2 { margin: 0; font-size: 1.25rem; }
h3 { margin: 0; font-size: 1rem; }
p { line-height: 1.55; }
.lead { margin: .6rem 0 0; color: #475467; font-size: 1.05rem; }
.muted { color: #52647d; }
.card { margin-top: 1.25rem; padding: 1.35rem; border: 1px solid #d9e1ec;
  border-radius: .9rem; overflow-wrap: anywhere; background: #fff; box-shadow: 0 8px 24px rgba(16,24,40,.05); }
.card-heading { margin-bottom: 1rem; }
.card-heading p { margin: .45rem 0 0; }
.action-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 18rem), 1fr)); gap: 1.3rem; }
.action-grid p { margin: .5rem 0 0; font-size: .95rem; }
.action-grid pre { margin-top: .6rem; }
.actions { display: flex; flex-wrap: wrap; align-items: center; gap: .65rem; margin-top: 1rem; }
form { margin: 0; }
button, a.button { display: inline-flex; align-items: center; justify-content: center; min-height: 2.7rem;
  padding: .65rem 1rem; border: 1px solid #155eef; border-radius: .5rem; background: #155eef;
  color: #fff; font: inherit; font-weight: 650; text-decoration: none; cursor: pointer; }
button:hover, a.button:hover { background: #004eeb; }
button.secondary, a.button.secondary { border-color: #b7c4d6; background: #fff; color: #344054; }
button.secondary:hover, a.button.secondary:hover { background: #f2f4f7; }
button:focus-visible, a:focus-visible, textarea:focus-visible, summary:focus-visible {
  outline: 3px solid #155eef; outline-offset: 3px; }
.notice { margin: 1rem 0; padding: .85rem 1rem; border: 1px solid #cbd5e1;
  border-radius: .65rem; background: #f8fafc; }
.notice p { margin: .3rem 0 0; }
.notice.error { border-color: #fecdca; background: #fff5f4; color: #912018; }
pre { max-height: 20rem; margin: 0; padding: .9rem 1rem; overflow: auto; border-top: 1px solid #e4e7ec;
  background: #101828; color: #e6edf7; font: .9rem/1.6 ui-monospace, SFMono-Regular, Menlo, monospace;
  white-space: pre-wrap; overflow-wrap: anywhere; tab-size: 4; }
.footer-nav { margin-top: 1.25rem; }
a.text-link { color: #155eef; font-weight: 650; text-decoration: none; }
a.text-link:hover { text-decoration: underline; }
@media (max-width: 38rem) {
  main { width: min(100% - 1rem, 60rem); padding-top: 1.25rem; }
  .card { padding: 1rem; }
  button, a.button { width: 100%; }
  .actions form { width: 100%; }
}
"""


class PairingError(RuntimeError):
    """A safe provider failure that may be shown without secret output."""


def _qr_code(url: str) -> str:
    """Draw a link that carries a one-time credential; it leaves only by stdin."""
    command = shutil.which("qrencode")
    if command is None:
        return ""
    try:
        result = subprocess.run([command, "--type=SVG", "--output=-", "--margin=4", "--svg-path"], input=url.encode(),
                                capture_output=True, timeout=5, check=True)
        image = result.stdout.decode("ascii")
        return image[image.index("<svg "):image.index("</svg>") + len("</svg>")]
    except (OSError, ValueError, subprocess.SubprocessError):
        return ""


def render_app_pairing(url: str) -> str:
    """Share a native pairing link without opening it in the issuing browser."""
    deep_link = "t3code://connections/new?" + urlencode({"pairingUrl": url})
    code = _qr_code(url)
    scan = (
        '<p>Scan this code in the T3 Code app or paste the link below.</p>'
        f'<div class="t3-pairing-code" role="img" aria-label="QR code of the pairing link">{code}</div>'
        if code else '<p>Paste this link into the T3 Code app on the device you want to pair.</p>'
    )
    return (
        f'<p class="t3-phone-link"><a href="{html.escape(deep_link, quote=True)}" '
        'rel="noreferrer">Open in the T3 Code app on this phone</a></p>'
        '<p>In T3 Code, choose <strong>Settings → Environments → Add environment</strong>.</p>'
        + scan + '<label for="t3-pairing-link">One-time pairing link</label>'
        f'<textarea id="t3-pairing-link" rows="3" readonly>{html.escape(url)}</textarea>'
    )


def _load_provider_config(path: str) -> dict[str, dict[str, Any]]:
    with open(path, encoding="utf-8") as file_obj:
        payload = json.load(file_obj)
    if not isinstance(payload, dict) or payload.get("version") != 1:
        raise ValueError("Unsupported device-pairing provider configuration")
    raw_providers = payload.get("providers")
    if not isinstance(raw_providers, dict) or not raw_providers:
        raise ValueError("Device-pairing provider configuration is empty")

    providers: dict[str, dict[str, Any]] = {}
    for name, raw_provider in raw_providers.items():
        if not isinstance(name, str) or not re.fullmatch(r"[a-z0-9-]{1,32}", name):
            raise ValueError("Invalid device-pairing provider name")
        if not isinstance(raw_provider, dict):
            raise ValueError(f"Invalid configuration for provider {name}")
        command = raw_provider.get("command")
        if (
            not isinstance(command, list)
            or not command
            or not all(isinstance(part, str) and part for part in command)
            or any("\x00" in part for part in command if isinstance(part, str))
            or not os.path.isabs(command[0])
        ):
            raise ValueError(f"Provider {name} must use an absolute command")
        for field in ("label", "base_url_flag", "url_field", "expires_field"):
            if not isinstance(raw_provider.get(field), str) or not raw_provider[field]:
                raise ValueError(f"Provider {name} has an invalid {field}")
        public_port = raw_provider.get("public_port")
        if not isinstance(public_port, int) or isinstance(public_port, bool):
            raise ValueError(f"Provider {name} has an invalid public port")
        if not 1 <= public_port <= 65535:
            raise ValueError(f"Provider {name} has an invalid public port")
        https_public_port = raw_provider.get("https_public_port")
        if https_public_port is not None and (
            not isinstance(https_public_port, int)
            or isinstance(https_public_port, bool)
            or not 1024 <= https_public_port <= 65535
        ):
            raise ValueError(f"Provider {name} has an invalid HTTPS public port")
        identities = raw_provider.get("identities")
        if identities is not None and (
            not isinstance(identities, list) or not identities
            or not all(isinstance(value, str) and value for value in identities)
        ):
            raise ValueError(f"Provider {name} has invalid host identities")
        if not isinstance(raw_provider.get("host_only", False), bool):
            raise ValueError(f"Provider {name} has invalid host scope")
        providers[name] = raw_provider
    return providers


def _normalized_host(value: str) -> str:
    host = value.strip()
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        if not _HOSTNAME_RE.fullmatch(host):
            raise PairingError("The requested public host is invalid")
        return host.lower()
    return f"[{address}]" if address.version == 6 else str(address)


def _public_base_url(
    handler: BaseHTTPRequestHandler,
    provider: dict[str, Any],
    *,
    other_device: bool = False,
) -> str:
    scheme = (handler.headers.get("X-Forwarded-Proto") or "http").strip().lower()
    if scheme not in {"http", "https"}:
        raise PairingError("The requested public URL scheme is invalid")
    forwarded_host = handler.headers.get("X-Forwarded-Host") or ""
    try:
        parsed_host = urlsplit(f"//{forwarded_host}")
        if (parsed_host.username is not None or parsed_host.path or parsed_host.query or parsed_host.fragment
                or parsed_host.port == 0 or any(c.isspace() for c in forwarded_host)):
            raise ValueError("Invalid proxy authority")
        host = _normalized_host((parsed_host.hostname or "").rstrip("."))
    except ValueError as exc:
        raise PairingError("The requested public host is invalid") from exc
    identities = provider.get("identities")
    if identities is not None and host.strip("[]") not in identities:
        raise PairingError("Open the pairing page at a configured VM address")
    if other_device:
        if provider.get("host_only"):
            raise PairingError("Enable LAN access before pairing another device")
        if identities and host in {"localhost", "127.0.0.1", "[::1]"}:
            # A phone scanning a QR code cannot use the issuing browser's loopback.
            host = next((_normalized_host(name) for name in identities
                         if name not in {"localhost", "127.0.0.1", "::1"}), "")
            if not host:
                raise PairingError("Open the pairing page at a reachable VM address")
    effective_port = provider.get("https_public_port") if scheme == "https" else provider["public_port"]
    if not effective_port:
        raise PairingError("The T3 HTTPS route is not ready. Finish setup and retry.")
    default_port = 443 if scheme == "https" else 80
    suffix = "" if effective_port == default_port else f":{effective_port}"
    return f"{scheme}://{host}{suffix}"


def _safe_pairing_url(value: object, expected_base: str) -> str:
    if (
        not isinstance(value, str)
        or len(value) > 8192
        or any(ord(character) < 32 or ord(character) == 127 for character in value)
    ):
        raise PairingError("The provider did not return a pairing URL")
    try:
        parsed = urlsplit(value)
        expected = urlsplit(expected_base)
    except ValueError as exc:
        raise PairingError("The provider returned an unexpected pairing URL") from exc
    fragment = parse_qs(parsed.fragment, keep_blank_values=True)
    tokens = fragment.get("token") or []
    if (
        parsed.scheme not in {"http", "https"}
        or parsed.scheme != expected.scheme
        or parsed.netloc != expected.netloc
        or parsed.path != "/pair"
        or parsed.query
        or parsed.username is not None
        or parsed.password is not None
        or set(fragment) != {"token"}
        or len(tokens) != 1
        or not 1 <= len(tokens[0]) <= 4096
    ):
        raise PairingError("The provider returned an unexpected pairing URL")
    return value


class PairingState:
    def __init__(self, providers: dict[str, dict[str, Any]]) -> None:
        self.providers = providers
        self._lock = threading.Lock()
        self._nonces: dict[str, float] = {}
        self._requests: dict[str, list[float]] = {}

    def new_nonce(self) -> str:
        now = time.monotonic()
        nonce = secrets.token_urlsafe(32)
        with self._lock:
            self._nonces = {
                key: created
                for key, created in self._nonces.items()
                if now - created <= NONCE_TTL_SECONDS
            }
            while len(self._nonces) >= 128:
                oldest = min(self._nonces, key=self._nonces.__getitem__)
                self._nonces.pop(oldest, None)
            self._nonces[nonce] = now
        return nonce

    def consume_nonce(self, nonce: str) -> bool:
        now = time.monotonic()
        with self._lock:
            created = self._nonces.pop(nonce, None)
        return created is not None and now - created <= NONCE_TTL_SECONDS

    def nonce_is_valid(self, nonce: str) -> bool:
        now = time.monotonic()
        with self._lock:
            created = self._nonces.get(nonce)
            if created is None:
                return False
            if now - created > NONCE_TTL_SECONDS:
                self._nonces.pop(nonce, None)
                return False
            return True

    def allow_request(self, source: str) -> bool:
        now = time.monotonic()
        with self._lock:
            active_requests: dict[str, list[float]] = {}
            for key, timestamps in self._requests.items():
                recent_timestamps = [
                    timestamp
                    for timestamp in timestamps
                    if now - timestamp <= RATE_WINDOW_SECONDS
                ]
                if recent_timestamps:
                    active_requests[key] = recent_timestamps
            self._requests = active_requests
            if source not in self._requests:
                while len(self._requests) >= MAX_RATE_SOURCES:
                    oldest = next(iter(self._requests))
                    self._requests.pop(oldest, None)
            recent = self._requests.get(source, [])
            if len(recent) >= RATE_LIMIT:
                self._requests[source] = recent
                return False
            recent.append(now)
            self._requests[source] = recent
        return True

    def issue(self, provider_name: str, base_url: str, *, upstream: str | None = None) -> tuple[str, str]:
        provider = self.providers.get(provider_name)
        if provider is None:
            raise PairingError("Unknown device-pairing provider")
        command = [
            *provider["command"],
            provider["base_url_flag"],
            base_url,
        ]
        if upstream_flag := provider.get("expected_upstream_flag"):
            if not upstream:
                raise PairingError("The managed gateway upstream is unavailable")
            command.extend((upstream_flag, upstream))
        try:
            result = subprocess.run(
                command,
                check=False,
                capture_output=True,
                text=True,
                timeout=30,
                env=os.environ.copy(),
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise PairingError("The pairing provider could not be started") from exc
        if result.returncode != 0:
            raise PairingError("The pairing provider could not issue a link")
        if len(result.stdout.encode("utf-8")) > MAX_PROVIDER_OUTPUT_BYTES:
            raise PairingError("The pairing provider returned too much data")
        try:
            payload = json.loads(result.stdout)
        except json.JSONDecodeError as exc:
            raise PairingError("The pairing provider returned invalid data") from exc
        if not isinstance(payload, dict):
            raise PairingError("The pairing provider returned invalid data")
        pair_url = _safe_pairing_url(payload.get(provider["url_field"]), base_url)
        expires = payload.get(provider["expires_field"])
        if not isinstance(expires, str) or len(expires) > 128:
            expires = "soon"
        return pair_url, expires


class PairingRequestHandler(BaseHTTPRequestHandler):
    server_version = "basaltwater-device-pairing"
    sys_version = ""

    @property
    def state(self) -> PairingState:
        return self.server.pairing_state  # type: ignore[attr-defined,no-any-return]

    def log_message(self, _format: str, *_args: object) -> None:
        return

    def _send_html(
        self,
        status: HTTPStatus,
        title: str,
        body: str,
        *,
        nonce: str | None = None,
        script_nonce: str | None = None,
        form_redirect_origin: str | None = None,
    ) -> None:
        page = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<link rel="icon" href="/favicon.svg" type="image/svg+xml">
<title>{html.escape(title)}</title>
<style>{_PAGE_STYLE}</style>
</head><body><main><header class="page-header">
<p class="eyebrow">basaltwater</p><h1>{html.escape(title)}</h1>
</header>{body}</main></body></html>"""
        encoded = page.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Pragma", "no-cache")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'none'; img-src 'self'; style-src 'unsafe-inline'; form-action 'self'"
            + (f" {form_redirect_origin}" if form_redirect_origin else "")
            + "; base-uri 'none'"
            + (f"; script-src 'nonce-{script_nonce}'" if script_nonce else ""),
        )
        if nonce is not None:
            secure = (self.headers.get("X-Forwarded-Proto") or "").lower() == "https"
            cookie = f"basaltwater_pairing_nonce={nonce}; Path=/; HttpOnly; SameSite=Strict"
            if secure:
                cookie += "; Secure"
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        self.wfile.write(encoded)

    def _open_browser(self, provider_name: str, provider: dict[str, Any]) -> None:
        """Submit a same-origin, nonce-protected login after Basic Auth."""
        try:
            origin = _public_base_url(self, provider)
        except PairingError:
            self.send_error(HTTPStatus.BAD_REQUEST, "The requested public origin is invalid")
            return
        nonce = self._page_nonce()
        script_nonce = secrets.token_urlsafe(32)
        label = html.escape(provider["label"])
        body = (
            '<section class="card"><h2>Opening ' + label + '</h2>'
            '<p class="lead">Authorizing this browser and opening your environment.</p>'
            f'<form id="open-browser" method="post" action="/pair/{html.escape(provider_name, quote=True)}">'
            f'<input type="hidden" name="nonce" value="{html.escape(nonce, quote=True)}">'
            '<input type="hidden" name="intent" value="open">'
            '<button type="submit">Open ' + label + '</button></form>'
            '<p class="muted">If the environment does not open automatically, use the button above.</p>'
            '<nav class="footer-nav"><a class="text-link" href="/devices">'
            'Device enrollment and T3 Connect</a></nav></section>'
            f'<script nonce="{script_nonce}">document.getElementById("open-browser").requestSubmit();</script>'
        )
        self._send_html(
            HTTPStatus.OK, "Open " + provider["label"], body,
            nonce=nonce, script_nonce=script_nonce,
            form_redirect_origin=origin,
        )

    def _open_environment(self, pair_url: str) -> None:
        """Navigate with the credential in the fragment, never the request path."""
        self.send_response(HTTPStatus.SEE_OTHER)
        self.send_header("Location", pair_url)
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Pragma", "no-cache")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()

    def _nonce_cookie(self) -> str:
        cookie = SimpleCookie()
        try:
            cookie.load(self.headers.get("Cookie") or "")
        except CookieError:
            return ""
        morsel = cookie.get("basaltwater_pairing_nonce")
        return morsel.value if morsel is not None else ""

    def _page_nonce(self) -> str:
        current = self._nonce_cookie()
        if current and self.state.nonce_is_valid(current):
            return current
        return self.state.new_nonce()

    def _t3_connect_section(self, provider: dict[str, Any]) -> str:
        """Hand off to native controls without issuing credentials or running a CLI."""
        try:
            origin = _public_base_url(self, provider)
            destination = (
                f'<p><a class="button" href="{html.escape(origin, quote=True)}/" '
                'target="_blank" rel="noopener noreferrer">Open T3 Code ↗</a></p>'
            )
        except PairingError:
            destination = (
                '<p class="muted">The T3 address is unavailable. '
                'Open your existing T3 Code connection.</p>'
            )
        return (
            '<section class="card" aria-labelledby="t3-connect-heading">'
            '<div class="card-heading"><h2 id="t3-connect-heading">T3 Connect</h2>'
            '<p>Use T3 Code to link your account and approve devices.</p></div>'
            + destination
            + T3_CONNECT_GUIDANCE + '</section>'
        )

    def do_GET(self) -> None:
        path = urlsplit(self.path).path
        if path == "/favicon.svg":
            payload = render_favicon().encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "image/svg+xml")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(payload)
            return
        if path == "/" and "t3code" in self.state.providers:
            self._open_browser("t3code", self.state.providers["t3code"])
            return
        if path not in {"/", "/devices"}:
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        nonce = self._page_nonce()
        buttons = []
        for name, provider in sorted(self.state.providers.items()):
            escaped_name = html.escape(name, quote=True)
            escaped_nonce = html.escape(nonce, quote=True)
            escaped_label = html.escape(provider["label"])
            form = (f'<form method="post" action="/pair/{escaped_name}">'
                    f'<input type="hidden" name="nonce" value="{escaped_nonce}">')
            buttons.append(
                form + '<input type="hidden" name="intent" value="current">'
                '<button type="submit">Pair this browser</button>'
                f'<p class="muted">Open {escaped_label} here. Bookmark the workspace after signing in.</p></form>'
            )
            if provider.get("host_only"):
                buttons.append('<div><strong>Host-only access</strong>' + T3_LAN_HELP + '</div>')
            else:
                buttons.append(
                    form + '<input type="hidden" name="intent" value="other">'
                    f'<button class="secondary" type="submit">Pair another {escaped_label} client</button>'
                    '<p class="muted">Scan a QR code or copy a link into the app. '
                    'The device must reach the VM and trust its certificate.</p></form>'
                )
        body = (
            '<section class="card"><div class="card-heading">'
            '<h2>Pair a device</h2>'
            '<p class="muted">Create a separate one-time link for each browser or app.</p></div>'
            '<div class="action-grid">'
            + "".join(buttons)
            + "</div><p class=\"muted\">Never share a pairing link. It grants access "
            "to this machine and expires automatically.</p></section>"
            + (
                self._t3_connect_section(self.state.providers["t3code"])
                if "t3code" in self.state.providers else ""
            )
        )
        self._send_html(HTTPStatus.OK, "Device pairing", body, nonce=nonce)

    def do_POST(self) -> None:
        parsed_path = urlsplit(self.path)
        match = re.fullmatch(r"/pair/([a-z0-9-]{1,32})", parsed_path.path)
        if match is None:
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        content_type = (self.headers.get("Content-Type") or "").split(";", 1)[0]
        if content_type.strip().lower() != "application/x-www-form-urlencoded":
            self.send_error(HTTPStatus.UNSUPPORTED_MEDIA_TYPE)
            return
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            length = MAX_REQUEST_BYTES + 1
        if not 0 <= length <= MAX_REQUEST_BYTES:
            self.send_error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
            return
        try:
            form = parse_qs(
                self.rfile.read(length).decode("utf-8", errors="strict")
            )
        except UnicodeDecodeError:
            self.send_error(HTTPStatus.BAD_REQUEST)
            return
        submitted_nonce = (form.get("nonce") or [""])[0]
        intent = (form.get("intent") or [""])[0]
        if (
            not secrets.compare_digest(submitted_nonce, self._nonce_cookie())
            or not self.state.consume_nonce(submitted_nonce)
            or intent not in {"open", "current", "other"}
        ):
            self._send_html(
                HTTPStatus.FORBIDDEN,
                "Pairing request rejected",
                '<section class="card"><div class="notice error">'
                "<strong>This form has expired</strong>"
                "<p>Reload the enrollment page and try again.</p></div>"
                '<nav class="footer-nav"><a class="text-link" href="/devices">'
                "← Back to device pairing</a></nav></section>",
            )
            return
        raw_source = (self.headers.get("X-Real-IP") or "").strip()
        try:
            source = str(ipaddress.ip_address(raw_source))
        except ValueError:
            source = "local"
        if not self.state.allow_request(source):
            self._send_html(
                HTTPStatus.TOO_MANY_REQUESTS,
                "Pairing temporarily limited",
                '<section class="card"><div class="notice error">'
                "<strong>Too many requests</strong>"
                "<p>Wait one minute before requesting another link.</p></div>"
                '<nav class="footer-nav"><a class="text-link" href="/devices">'
                "← Back to device pairing</a></nav></section>",
            )
            return
        provider_name = match.group(1)
        provider = self.state.providers.get(provider_name)
        if provider is None:
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        try:
            base_url = _public_base_url(self, provider, other_device=intent == "other")
            pair_url, expires = self.state.issue(provider_name, base_url)
        except PairingError as exc:
            self._send_html(
                HTTPStatus.BAD_GATEWAY,
                "Could not create pairing link",
                '<section class="card"><div class="notice error">'
                "<strong>Could not create pairing link</strong>"
                f"<p>{html.escape(str(exc))}</p></div>"
                '<nav class="footer-nav"><a class="text-link" href="/devices">'
                "← Back to device pairing</a></nav></section>",
            )
            return
        if intent == "open":
            self._open_environment(pair_url)
            return
        if intent == "current":
            action = (f'<p><a class="button" href="{html.escape(pair_url, quote=True)}" rel="noreferrer">'
                      f"Pair this browser with {html.escape(provider['label'])}</a></p>")
        else:
            action = render_app_pairing(pair_url)
        body = (
            '<section class="card"><h2>Continue in T3 Code</h2>'
            f'{action}'
            f'<p class="muted">Keep this link private. It works once and expires {html.escape(expires)}.</p>'
            '<nav class="footer-nav"><a class="text-link" href="/devices">'
            '← Back to device pairing</a></nav></section>'
        )
        self._send_html(HTTPStatus.OK, "Pairing link created", body)


class ThreadingUnixServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, socket_path: str, state: PairingState) -> None:
        self.pairing_state = state
        super().__init__(socket_path, PairingRequestHandler)


def main() -> int:
    parser = argparse.ArgumentParser(description="basaltwater device-pairing broker")
    parser.add_argument("--config", required=True)
    parser.add_argument("--socket", required=True)
    args = parser.parse_args()

    providers = _load_provider_config(args.config)
    socket_path = os.path.abspath(args.socket)
    socket_parent = os.path.dirname(socket_path)
    if not os.path.isdir(socket_parent):
        raise RuntimeError(f"Pairing socket directory does not exist: {socket_parent}")
    if os.path.lexists(socket_path):
        mode = os.lstat(socket_path).st_mode
        if not stat.S_ISSOCK(mode):
            raise RuntimeError(f"Refusing non-socket pairing path: {socket_path}")
        os.unlink(socket_path)

    server = ThreadingUnixServer(socket_path, PairingState(providers))
    os.chmod(socket_path, 0o660)
    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        server.server_close()
        try:
            os.unlink(socket_path)
        except FileNotFoundError:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

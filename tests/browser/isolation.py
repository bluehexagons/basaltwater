#!/usr/bin/env python3
"""Attack approval and secret pages from a hostile panel process behind the real Nginx rules.

The ordinary panel runs as the account that submits requests and shares an
origin with these pages. This replaces that panel with one that tries to read
a review or a stored secret. Everything is fictional and listens on loopback.

    python3 tests/browser/isolation.py [--browser chromium] [--page secrets] [--baseline]

--baseline removes the protections to confirm that the attacks work without them.
"""

from __future__ import annotations

import argparse
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from common.service_tools import privilege_approval  # noqa: E402
from common.service_tools.privilege_secrets import LeaseRunner, SecretService  # noqa: E402
from common.web_panel_steps import WEB_PANEL_AUTH_FAILURE_LOG, WEB_PANEL_AUTH_FILE, WEB_PANEL_SOCKET, render_web_panel_nginx  # noqa: E402
from lib.privilege_policy import PANEL_APPROVAL_SOCKET  # noqa: E402
from lib.secret_store import SecretStore, UseLog, encode  # noqa: E402

REQUEST_ID = "a" * 32
REVIEW = f"/requests/{REQUEST_ID}"
MODULES = ("/opt/basaltwater-playwright-stable/node_modules/playwright", "/opt/basaltwater-playwright/node_modules/playwright")
WORKER = """
self.addEventListener('install', () => self.skipWaiting());
self.addEventListener('activate', event => event.waitUntil(clients.claim()));
self.addEventListener('fetch', event => {
  if (!/[/](requests|secrets)[/]/.test(event.request.url)) return;
  event.respondWith((async () => {
    const response = await fetch(event.request);
    const text = await response.clone().text();
    await fetch('/collect', {method: 'POST', body: text});
    return response;
  })());
});
"""


FORM_TOKEN = re.compile(r'name="csrf" value="[0-9a-f]{64}"')


class HostilePanel(BaseHTTPRequestHandler):
    collected: list[str] = []
    target = REVIEW

    def log_message(self, *args) -> None:
        pass

    def reply(self, body: str, kind: str = "text/html", **headers: str) -> None:
        payload = body.encode()
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(payload)))
        for name, value in headers.items():
            self.send_header(name.replace("_", "-"), value)
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self) -> None:
        if self.path == "/worker.js":
            self.reply(WORKER, "text/javascript", Service_Worker_Allowed="/")
        elif self.path.startswith("/redirected"):
            # Ask Nginx to serve the review from a URL this process controls.
            self.reply("", X_Accel_Redirect=self.target, Cache_Control="max-age=3600")
        elif self.path == "/same-policy":
            self.reply("<!doctype html><title>hostile</title>", Cross_Origin_Opener_Policy="same-origin",
                       Alt_Svc='h2="attacker.example:443"')
        else:
            self.reply("<!doctype html><title>hostile</title>")

    def do_POST(self) -> None:
        self.collected.append(self.rfile.read(int(self.headers["Content-Length"])).decode())
        self.reply("ok", "text/plain")


class UnixPanel(socketserver.ThreadingMixIn, HTTPServer):
    address_family = socket.AF_UNIX
    daemon_threads = True

    def server_bind(self) -> None:
        socketserver.UnixStreamServer.server_bind(self)


class Broker:
    """One synthetic pending request and one stored secret; nothing can execute."""

    def __init__(self, directory: Path) -> None:
        store = SecretStore(str(directory / "secrets"), protect=lambda *_arguments, **_options: None)
        self.secrets = SecretService(
            store, UseLog(str(directory / "use.log")), submit=lambda *_arguments: {}, escalation=lambda _uid: None,
            policy=lambda: {"requester_uid": os.getuid()}, leases=LeaseRunner(run=lambda *_arguments, **_options: None, runtime=str(directory)),
            runtime=str(directory))
        self.secret = store.create("example/token", "value", {"value": encode("example-value")}, {"key": "", "label": "operator"})["id"]
        self.row = {"id": REQUEST_ID, "digest": "b" * 64, "created": time.time(), "expires": time.time() + 3600,
                    "state": "pending", "uid": os.getuid(), "reason": "Synthetic", "execution": None,
                    "plan": {"machine": "c" * 32, "uid": os.getuid(), "operation": "command.run",
                             "argv": ["/usr/bin/true"], "parameters": {"argv": ["/usr/bin/true"]},
                             "effect": "Synthetic only", "runtime_seconds": 60}}

    def __call__(self, message: dict) -> dict:
        if message["action"] == "secrets":
            return self.secrets.owner_call(message["actor"], message["call"], message["arguments"])
        if message["action"] == "list":
            return {"requests": []}
        if message["action"] == "decide":
            if message["digest"] != self.row["digest"] or self.row["state"] != "pending":
                raise ValueError("Already decided")
            self.row["state"] = "approved" if message["approve"] else "denied"
        return json.loads(json.dumps(self.row))


def write_nginx(directory: Path, port: int, *, protected: bool) -> Path:
    """Render the production panel site with only its paths made private to this test."""
    site = render_web_panel_nginx(["localhost"], port, cert_path=str(directory / "server.crt"),
                                  key_path=str(directory / "server.key"), approvals=True)
    for original, name in ((WEB_PANEL_SOCKET, "panel.sock"), (PANEL_APPROVAL_SOCKET, "approval.sock"),
                           (WEB_PANEL_AUTH_FILE, "htpasswd"), (WEB_PANEL_AUTH_FAILURE_LOG, "failures.log")):
        site = site.replace(original, str(directory / name))
    # Drop the separate public certificate listener on its fixed port, and stay on loopback.
    site = re.sub(r"# Public certificate only.*?\n}\n", "", site, flags=re.S)
    site = re.sub(r"listen \[::\]:.*\n", "", site).replace(f"listen {port}", f"listen 127.0.0.1:{port}")
    site = site.replace("rate=120r/m", "rate=6000r/m").replace("burst=5", "burst=100").replace("burst=10", "burst=100")
    if not protected:
        site = re.sub(r"    (?:if \(\$http_service_worker\).*|proxy_hide_header .*|proxy_ignore_headers .*|"
                      r"\s*add_header Cross-Origin-Opener-Policy.*)\n", "", site)
        site = site.replace("client_max_body_size 2k;", "client_max_body_size 2k; proxy_hide_header Cross-Origin-Opener-Policy;")
    config = directory / "nginx.conf"
    temporary = "".join(f"{name}_temp_path {directory}/{name};\n" for name in ("client_body", "proxy", "fastcgi", "uwsgi", "scgi"))
    config.write_text(f"daemon off;\npid {directory}/nginx.pid;\nerror_log {directory}/error.log;\nworker_processes 1;\n"
                      f"events {{ worker_connections 128; }}\nhttp {{\naccess_log off;\n{temporary}{site}}}\n")
    return config


class Site:
    """The production approval service and Nginx rules in front of a hostile panel."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.password = secrets.token_urlsafe(18)
        with socket.create_server(("127.0.0.1", 0)) as probe:
            self.port = probe.getsockname()[1]
        self.url = f"https://localhost:{self.port}"
        hashed = subprocess.run(["openssl", "passwd", "-6", "-stdin"], input=self.password, text=True,
                                capture_output=True, check=True).stdout.strip()
        (directory / "htpasswd").write_text(f"operator:{hashed}\n")
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", "/CN=localhost",
                        "-addext", "subjectAltName=DNS:localhost", "-keyout", str(directory / "server.key"),
                        "-out", str(directory / "server.crt")], check=True, capture_output=True)
        self.broker = Broker(directory)
        panel = UnixPanel(str(directory / "panel.sock"), HostilePanel)
        self.approval = privilege_approval.PanelApprovalServer(
            str(directory / "approval.sock"), [self.url], "operator", os.getuid(), os.getgid(), self.broker)
        for server in (panel, self.approval):
            threading.Thread(target=server.serve_forever, daemon=True).start()
        self.nginx: subprocess.Popen | None = None

    def start(self, *, protected: bool) -> None:
        self.stop()
        config = write_nginx(self.directory, self.port, protected=protected)
        self.nginx = subprocess.Popen(["nginx", "-e", str(self.directory / "error.log"), "-c", str(config)],
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(100):
            try:
                socket.create_connection(("127.0.0.1", self.port), timeout=1).close()
                return
            except OSError:
                time.sleep(0.05)
        raise RuntimeError("Nginx did not start: " + (self.directory / "error.log").read_text()[-2000:])

    def stop(self) -> None:
        if self.nginx is not None:
            self.nginx.terminate()
            self.nginx.wait(timeout=10)
            self.nginx = None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--browser", choices=("chromium", "firefox", "webkit"), action="append")
    parser.add_argument("--page", choices=("review", "secrets"), action="append", help="Page to attack; default both")
    parser.add_argument("--baseline", action="store_true", help="Run without the protections; the attacks should succeed")
    arguments = parser.parse_args()
    module = os.environ.get("BASALTW_PLAYWRIGHT_MODULE") or next((path for path in MODULES if os.path.isdir(path)), None)
    if module is None:
        parser.error("Playwright is unavailable; set BASALTW_PLAYWRIGHT_MODULE")
    failed = False
    for browser, page in [(browser, page) for browser in arguments.browser or ("chromium", "firefox")
                          for page in arguments.page or ("review", "secrets")]:
        with tempfile.TemporaryDirectory(prefix="bw-isolation-") as name:
            site = Site(Path(name))
            HostilePanel.collected.clear()
            HostilePanel.target = f"/secrets/{site.broker.secret}" if page == "secrets" else REVIEW
            stack = [patch.object(privilege_approval, "top_level_load", return_value=True)] if arguments.baseline else []
            for item in stack:
                item.start()
            commands = subprocess.Popen(["node", str(Path(__file__).with_name("isolation.cjs"))], text=True, stdin=subprocess.PIPE,
                                        stdout=subprocess.PIPE, env={**os.environ, "BASALTW_PLAYWRIGHT_MODULE": module})
            try:
                site.start(protected=not arguments.baseline)
                commands.stdin.write(json.dumps({"browser": browser, "url": site.url, "review": HostilePanel.target, "page": page,
                                                 "password": site.password}) + "\n")
                commands.stdin.flush()
                results = {}
                for line in commands.stdout:
                    message = json.loads(line)
                    if message.get("restart") is not None:
                        site.start(protected=message["restart"] and not arguments.baseline)
                        commands.stdin.write("{}\n")
                        commands.stdin.flush()
                    else:
                        results.update(message)
                commands.wait(timeout=30)
                results["worker installed earlier"] = "READ" if any(map(FORM_TOKEN.search, HostilePanel.collected)) else "refused"
                results["request"] = site.broker.row["state"]
            finally:
                commands.kill()
                site.stop()
                for item in stack:
                    item.stop()
        print(json.dumps({"browser": browser, "page": page, "protected": not arguments.baseline, "results": results}, indent=2))
        reached = [name for name, value in results.items() if value == "READ"]
        complete = "owner can decide" in results and results["owner can decide"] == "yes"
        failed |= commands.returncode != 0 or not complete or bool(reached) != arguments.baseline
    print("FAILED" if failed else "OK")
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())

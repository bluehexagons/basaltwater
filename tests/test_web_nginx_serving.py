"""Serve generated Nginx configuration and check real static-site responses."""

from __future__ import annotations

import http.client
import os
from pathlib import Path
import re
import shutil
import socket
import ssl
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

from common import godot_web_steps
from common.service_tools import basaltwater_web
from common.web_panel_steps import render_web_panel_nginx
from lib.config import WEB_PANEL_CA_HTTP_PORT
from lib.headscale import server as headscale_server
from lib.nginx_config import generate_merged_nginx_config


_NGINX = shutil.which("nginx", path=f"{os.environ.get('PATH', '')}:/usr/sbin")
_OPENSSL = shutil.which("openssl")
_IMMUTABLE = "public, max-age=31536000, immutable"


def _free_ports(count: int) -> list[int]:
    sockets = [socket.create_server(("127.0.0.1", 0)) for _ in range(count)]
    try:
        return [item.getsockname()[1] for item in sockets]
    finally:
        for item in sockets:
            item.close()


@unittest.skipUnless(
    _NGINX and _OPENSSL and os.path.isfile("/etc/nginx/mime.types"), "requires local Nginx and OpenSSL",
)
class NginxServingCase(unittest.TestCase):
    """Run one unprivileged loopback Nginx per class from generated configuration."""

    root: Path

    @classmethod
    def site_config(cls) -> str:
        raise NotImplementedError

    @classmethod
    def write(cls, files: dict[str, str]) -> None:
        for name, content in files.items():
            path = cls.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")

    @classmethod
    def setUpClass(cls) -> None:
        directory = tempfile.TemporaryDirectory()
        cls.addClassCleanup(directory.cleanup)
        # Nginx refuses symlinked ancestors, which some temporary roots contain.
        cls.root = Path(directory.name).resolve()
        cert, key = cls.root / "cert.pem", cls.root / "key.pem"
        subprocess.run(
            [_OPENSSL, "req", "-x509", "-nodes", "-days", "1", "-newkey", "ec",
             "-pkeyopt", "ec_paramgen_curve:prime256v1", "-keyout", str(key), "-out", str(cert),
             "-subj", "/CN=example.com"], check=True, capture_output=True, timeout=30,
        )
        cls.http_port, cls.https_port = _free_ports(2)
        site = re.sub(r"\n    listen \[::\]:[^\n]*", "", cls.site_config())
        site = re.sub(r"listen 80\b", f"listen 127.0.0.1:{cls.http_port}", site)
        site = re.sub(r"listen (?:443|8443) ssl", f"listen 127.0.0.1:{cls.https_port} ssl", site)
        # A test that names its own files below the root keeps them.
        site = re.sub(rf"ssl_certificate (?!{re.escape(str(cls.root))})[^;]+;", f"ssl_certificate {cert};", site)
        site = re.sub(rf"ssl_certificate_key (?!{re.escape(str(cls.root))})[^;]+;", f"ssl_certificate_key {key};", site)
        temporary = "".join(
            f"    {name}_temp_path {cls.root}/tmp;\n"
            for name in ("client_body", "proxy", "fastcgi", "uwsgi", "scgi")
        )
        config = cls.root / "nginx.conf"
        config.write_text(
            f"daemon off;\nmaster_process off;\npid {cls.root}/nginx.pid;\nerror_log {cls.root}/error.log;\n"
            "events {}\nhttp {\n    include /etc/nginx/mime.types;\n"
            f"    default_type application/octet-stream;\n    access_log off;\n{temporary}{site}\n}}\n",
            encoding="utf-8",
        )
        process = subprocess.Popen(
            [_NGINX, "-c", str(config)], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
        )
        cls.addClassCleanup(cls._stop, process)
        deadline = time.monotonic() + 10
        while True:
            try:
                socket.create_connection(("127.0.0.1", cls.https_port), timeout=1).close()
                return
            except OSError:
                if process.poll() is not None or time.monotonic() > deadline:
                    raise AssertionError((cls.root / "error.log").read_text()) from None
                time.sleep(0.02)

    @staticmethod
    def _stop(process: subprocess.Popen) -> None:
        process.terminate()
        process.communicate(timeout=10)

    def get(self, path: str, *, https: bool = True) -> tuple[int, http.client.HTTPMessage, str]:
        if https:
            context = ssl._create_unverified_context()
            connection = http.client.HTTPSConnection("127.0.0.1", self.https_port, timeout=5, context=context)
        else:
            connection = http.client.HTTPConnection("127.0.0.1", self.http_port, timeout=5)
        try:
            connection.request("GET", path, headers={"Host": "example.com"})
            response = connection.getresponse()
            return response.status, response.headers, response.read().decode("utf-8")
        finally:
            connection.close()

    def assert_page(self, path: str, status: int, body: str) -> http.client.HTTPMessage:
        actual, headers, content = self.get(path)
        self.assertEqual((actual, body in content), (status, True), (path, content))
        return headers


class TestDeployedStaticSites(NginxServingCase):
    @classmethod
    def site_config(cls) -> str:
        cls.write({
            "site/index.html": "home",
            "site/about.htm": "about",
            "site/404.htm": "root missing",
            "site/style.css": "css",
            "site/photo-20240115.jpg": "jpg",
            "site/main.3f2a9c1b.js": "js",
            "site/_astro/page.B7xQ.css": "css",
            "site/module.mjs": "module",
            "site/sw.js": "worker",
            "site/_immutable/entry-Q7PA27VF.js": "bundle",
            "site/_immutable/index.html": "page",
            "site/app.webmanifest": "{}",
            "site/.well-known/security.txt": "contact",
            "site/.env": "private",
            "docs/index.html": "docs",
            "docs/404.html": "docs missing",
            "app/index.html": "app",
            "app/assets/app.js": "js",
            "app/_immutable/style-UVWXYZ23.css": "css",
            "app/_immutable/logo-SV23QB7Y.webp": "image",
            "plain/index.html": "plain",
        })
        deployments = [
            {"path": path, "needs_proxy": False, "serve_path": str(cls.root / name),
             "project_type": "static", "spa": spa}
            for path, name, spa in (
                ("/", "site", False), ("/docs", "docs", False), ("/app", "app", True), ("/plain", "plain", False),
            )
        ]
        with patch("lib.nginx_config.get_ssl_cert_path", return_value=("/cert", "/key")):
            return generate_merged_nginx_config("example.com", deployments, enable_https_redirect=False)

    def test_pages_and_clean_urls(self) -> None:
        for path, body in (("/", "home"), ("/about", "about"), ("/about.htm", "about"),
                           ("/docs/", "docs"), ("/app/", "app")):
            with self.subTest(path=path):
                self.assert_page(path, 200, body)

    def test_each_site_supplies_its_own_not_found_page(self) -> None:
        for path, body in (("/missing", "root missing"), ("/nested/missing.css", "root missing"),
                           ("/docs/nested/missing", "docs missing"), ("/plain/missing", "404 Not Found")):
            with self.subTest(path=path):
                headers = self.assert_page(path, 404, body)
                self.assertEqual(headers.get_all("Cache-Control"), ["no-cache"])
                self.assertTrue(headers["Content-Type"].startswith("text/html"))

    def test_client_routes_fall_back_but_missing_code_does_not(self) -> None:
        headers = self.assert_page("/app/account/settings", 200, "app")
        self.assertEqual(headers.get_all("Cache-Control"), ["no-cache"])
        self.assert_page("/app/report.pdf", 200, "app")
        for path in ("/app/assets/old.js", "/app/assets/old.css", "/app/engine.wasm",
                     "/app/_immutable/logo-MISS1NG8.webp"):
            with self.subTest(path=path):
                headers = self.assert_page(path, 404, "404 Not Found")
                self.assertEqual(headers.get_all("Cache-Control"), ["no-cache"])

    def test_only_content_addressed_names_are_cached(self) -> None:
        for path, policy in (
            ("/", "no-cache"), ("/style.css", "no-cache"), ("/photo-20240115.jpg", "no-cache"),
            ("/main.3f2a9c1b.js", _IMMUTABLE), ("/_astro/page.B7xQ.css", _IMMUTABLE),
            ("/_immutable/entry-Q7PA27VF.js", _IMMUTABLE),
            ("/app/_immutable/style-UVWXYZ23.css", _IMMUTABLE),
            ("/app/_immutable/logo-SV23QB7Y.webp", _IMMUTABLE),
            ("/_immutable/index.html", "no-cache"), ("/sw.js", "no-cache"),
        ):
            with self.subTest(path=path):
                status, headers, _body = self.get(path)
                self.assertEqual(status, 200)
                self.assertEqual(headers.get_all("Cache-Control"), [policy])
        self.assertEqual(self.get("/main.ffff1111.js")[1].get_all("Cache-Control"), ["no-cache"])

    def test_module_and_manifest_types(self) -> None:
        self.assertIn("application/javascript", self.get("/module.mjs")[1]["Content-Type"])
        self.assertIn("application/manifest+json", self.get("/app.webmanifest")[1]["Content-Type"])
        self.assertIn("text/css", self.get("/style.css")[1]["Content-Type"])

    def test_security_headers_cover_pages_and_errors(self) -> None:
        for path in ("/", "/missing"):
            with self.subTest(path=path):
                headers = self.get(path)[1]
                self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
                self.assertEqual(headers["Referrer-Policy"], "strict-origin-when-cross-origin")
                self.assertIn("max-age=", headers["Strict-Transport-Security"])
                self.assertIsNone(self.get(path, https=False)[1]["Strict-Transport-Security"])

    def test_only_well_known_dot_paths_are_public(self) -> None:
        self.assert_page("/.well-known/security.txt", 200, "contact")
        for path in ("/.env", "/.well-known/.env"):
            with self.subTest(path=path):
                self.assertEqual(self.get(path)[0], 403)


class TestPreviewGateway(NginxServingCase):
    @classmethod
    def site_config(cls) -> str:
        cls.write({
            "index.html": "landing",
            "sites/dev/guide/index.html": "guide",
            "sites/dev/guide/about.htm": "about",
            "sites/dev/guide/404.htm": "guide missing",
            "sites/dev/game/index.html": "game",
            f"sites/dev/game/{godot_web_steps.GODOT_PROFILE_FILE}": "godot\n",
        })
        with patch.object(godot_web_steps, "GODOT_WEB_ROOT", str(cls.root)):
            return godot_web_steps.render_nginx_config("/cert", "/key")

    def test_previews_match_deployed_pages_and_errors(self) -> None:
        self.assert_page("/", 200, "landing")
        for path, status, body in (
            ("/sites/dev/guide/", 200, "guide"), ("/sites/dev/guide/about", 200, "about"),
            ("/sites/dev/guide/nested/missing", 404, "guide missing"),
            ("/sites/dev/game/missing.js", 404, "404 Not Found"), ("/sites/other/missing", 404, "404 Not Found"),
        ):
            with self.subTest(path=path):
                headers = self.assert_page(path, status, body)
                self.assertEqual(headers["Cache-Control"], "no-cache")

    def test_only_godot_sites_are_isolated(self) -> None:
        for path, policy in (("/sites/dev/game/", "same-origin"), ("/sites/dev/game/missing.js", "same-origin"),
                             ("/sites/dev/guide/", None)):
            with self.subTest(path=path):
                self.assertEqual(self.get(path)[1]["Cross-Origin-Opener-Policy"], policy)


class TestPublicName(NginxServingCase):
    """One trusted name beside the addresses that keep this machine's own certificate."""

    NAME = "vm.mesh.example.com"

    @classmethod
    def site_config(cls) -> str:
        cls.write({"index.html": "landing"})
        public = {"name": cls.NAME, "certificate": f"{cls.root}/public.pem", "certificate_key": f"{cls.root}/public.key"}
        subprocess.run(
            [_OPENSSL, "req", "-x509", "-nodes", "-days", "1", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
             "-keyout", public["certificate_key"], "-out", public["certificate"], "-subj", f"/CN={cls.NAME}",
             "-addext", f"subjectAltName=DNS:{cls.NAME}"], check=True, capture_output=True, timeout=30,
        )
        cls.forward_port, cls.panel_port, ca_port = _free_ports(3)
        route = {"listen": cls.forward_port, "name": "app", "owner": "agent", "profile": "general",
                 "target_host": "127.0.0.1", "target_port": 9}
        policy = {"access_sources": [], "certificate": "/cert", "certificate_key": "/key", "public_name": public}
        with patch.object(godot_web_steps, "GODOT_WEB_ROOT", str(cls.root)):
            shared = godot_web_steps.render_nginx_config("/cert", "/key", public_name=public)
        forward = basaltwater_web.render_forward_nginx([route], policy)
        panel = render_web_panel_nginx(["vm.example.test", cls.NAME, "192.0.2.10"], cls.panel_port,
                                       cert_path="/cert", key_path="/key", public_name=public)
        panel = panel.replace("/var/log/nginx/", f"{cls.root}/").replace(
            f"listen {WEB_PANEL_CA_HTTP_PORT}", f"listen 127.0.0.1:{ca_port}")
        return re.sub(rf"listen ({cls.forward_port}|{cls.panel_port}) ssl", r"listen 127.0.0.1:\1 ssl", shared + forward + panel)

    def test_only_the_public_name_uses_the_public_certificate(self) -> None:
        own, public = ((self.root / name).read_text() for name in ("cert.pem", "public.pem"))
        for port in (self.https_port, self.forward_port, self.panel_port):
            for name, expected in ((self.NAME, public), ("vm.example.test", own), ("192.0.2.10", own), (None, own)):
                with self.subTest(port=port, name=name):
                    context = ssl._create_unverified_context()
                    with socket.create_connection(("127.0.0.1", port), timeout=5) as raw, \
                            context.wrap_socket(raw, server_hostname=name) as stream:
                        self.assertEqual(expected, ssl.DER_cert_to_PEM_cert(stream.getpeercert(True) or b""))

    def test_both_names_serve_the_same_site(self) -> None:
        for name in (self.NAME, "vm.example.test"):
            with self.subTest(name=name):
                connection = http.client.HTTPSConnection("127.0.0.1", self.https_port, timeout=5,
                                                         context=ssl._create_unverified_context())
                self.addCleanup(connection.close)
                connection.request("GET", "/", headers={"Host": name})
                self.assertIn("landing", connection.getresponse().read().decode())


class TestPublishedCertificates(NginxServingCase):
    @classmethod
    def site_config(cls) -> str:
        cls.write({"published/agent-1.mesh.example.com.pem": "chain", "published/agent-1.mesh.example.com.csr": "request",
                   "secret.pem": "secret"})
        with patch.object(headscale_server, "CERTIFICATES", f"{cls.root}/published"):
            site = headscale_server.render_nginx("vpn.example.com")
        return site.replace("127.0.0.1:8080", f"127.0.0.1:{_free_ports(1)[0]}")

    def test_the_control_site_publishes_certificates_only(self) -> None:
        self.assert_page("/basaltwater/certificates/agent-1.mesh.example.com.pem", 200, "chain")
        self.assert_page("/basaltwater/certificates/missing.pem", 404, "")
        # Everything else is a request to Headscale, which does not run here.
        for name in ("agent-1.mesh.example.com.csr", "", "%2e%2e/secret.pem", "..%2fsecret.pem", "%2e%2e%2fsecret.pem"):
            with self.subTest(name=name):
                self.assert_page("/basaltwater/certificates/" + name, 502, "")


# The shared base has no site of its own to serve.
del NginxServingCase


if __name__ == "__main__":
    unittest.main()

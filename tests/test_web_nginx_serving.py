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
        site = re.sub(r"ssl_certificate [^;]+;", f"ssl_certificate {cert};", site)
        site = re.sub(r"ssl_certificate_key [^;]+;", f"ssl_certificate_key {key};", site)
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
            "site/app.webmanifest": "{}",
            "site/.well-known/security.txt": "contact",
            "site/.env": "private",
            "docs/index.html": "docs",
            "docs/404.html": "docs missing",
            "app/index.html": "app",
            "app/assets/app.js": "js",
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
        for path in ("/app/assets/old.js", "/app/assets/old.css", "/app/engine.wasm"):
            with self.subTest(path=path):
                self.assert_page(path, 404, "404 Not Found")

    def test_only_content_addressed_names_are_cached(self) -> None:
        for path, policy in (
            ("/", "no-cache"), ("/style.css", "no-cache"), ("/photo-20240115.jpg", "no-cache"),
            ("/main.3f2a9c1b.js", _IMMUTABLE), ("/_astro/page.B7xQ.css", _IMMUTABLE),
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


# The shared base has no site of its own to serve.
del NginxServingCase


if __name__ == "__main__":
    unittest.main()

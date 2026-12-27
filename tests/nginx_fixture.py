"""Disposable unprivileged Nginx fixture shared by HTTP and browser tests."""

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


_NGINX = shutil.which("nginx", path=f"{os.environ.get('PATH', '')}:/usr/sbin")
OPENSSL = shutil.which("openssl")


def free_ports(count: int) -> list[int]:
    sockets = [socket.create_server(("127.0.0.1", 0)) for _ in range(count)]
    try:
        return [item.getsockname()[1] for item in sockets]
    finally:
        for item in sockets:
            item.close()


AVAILABLE = bool(_NGINX and OPENSSL and os.path.isfile("/etc/nginx/mime.types"))


@unittest.skipUnless(AVAILABLE, "requires local Nginx and OpenSSL")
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
            [OPENSSL, "req", "-x509", "-nodes", "-days", "1", "-newkey", "ec",
             "-pkeyopt", "ec_paramgen_curve:prime256v1", "-keyout", str(key), "-out", str(cert),
             "-subj", "/CN=example.com"], check=True, capture_output=True, timeout=30,
        )
        cls.http_port, cls.https_port = free_ports(2)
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

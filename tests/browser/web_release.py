"""Rehearse two releases on disposable, generated Nginx routes with a sibling Go API."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
import subprocess
import time
import unittest
from unittest.mock import patch
import urllib.request

from common.browser_automation_steps import verify_playwright_release
from lib.agent.browser import _environment, _runtime, browser_node
from lib.manifest_output import check_output
from lib.manifest_site_check import check_site
from lib.nginx_config import generate_merged_nginx_config
from lib.static_publication import artifact_hashes
from lib.static_release import snapshot_static_release
from tests import nginx_fixture

_EXAMPLES = Path(__file__).resolve().parents[2] / "docs/examples/builds"


def stage_site(source: Path, destination: Path) -> None:
    destination.mkdir()
    snapshot_static_release(str(source), str(destination), ["."])


def static_route(directory: Path, mount: str, spa: bool) -> dict:
    return {"path": mount, "needs_proxy": False, "serve_path": str(directory), "project_type": "static", "spa": spa}


def next_release(directory: Path) -> None:
    """Change the details module and propagate its new name through the entry script and HTML."""
    assets = directory / "_immutable"
    old, new = "Draft details", "Updated draft details"
    for name in ("details", "editor"):
        original, = assets.glob(f"{name}-*.js")
        before = original.read_bytes()
        if hashlib.sha256(before).hexdigest()[:12] not in original.name:
            raise ValueError("The example must fingerprint its actual script bytes.")
        body = before.replace(old.encode(), new.encode())
        if body == before:
            raise ValueError("Expected a reference to the previous release.")
        old, new = original.name, f"{name}-{hashlib.sha256(body).hexdigest()[:12]}.js"
        (assets / new).write_bytes(body)
        original.unlink()
    index = directory / "index.html"
    index.write_text(index.read_text().replace(old, new).replace("Field notes", "Field notes, revised"))


class WebRelease(nginx_fixture.NginxServingCase):
    @classmethod
    def site_config(cls):
        port, = nginx_fixture.free_ports(1)
        binary = cls.root / "api"
        subprocess.run(["go", "build", "-p", "1", "-trimpath", "-o", str(binary), "."],
                       env={**os.environ, "GOWORK": "off", "GOTOOLCHAIN": "local", "GOPROXY": "off", "GOMAXPROCS": "1"},
                       cwd=_EXAMPLES / "spa-go", check=True, timeout=120)
        api = subprocess.Popen([str(binary)], env={"HOST": "127.0.0.1", "PORT": str(port)})
        cls.addClassCleanup(cls._stop, api)
        deadline = time.monotonic() + 5
        while True:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=1) as response:
                    if response.read() != b"ok\n":
                        raise AssertionError("Unexpected API readiness response")
                break
            except OSError:
                if api.poll() is not None or time.monotonic() >= deadline:
                    raise
                time.sleep(.02)

        stage_site(_EXAMPLES / "ready-static/public", cls.root / "guide")
        stage_site(_EXAMPLES / "spa-go/public", cls.root / "app")
        index = cls.root / "app/index.html"
        # Keep one asset identical across releases to test reuse after the switch.
        style = b"html { color-scheme: light; }"
        shared = "_immutable/shared-" + hashlib.sha256(style).hexdigest()[:12] + ".css"
        (index.parent / shared).write_bytes(style)
        base = f'<base href="/app/"><link rel="stylesheet" href="{shared}">'
        index.write_text(index.read_text().replace('<base href="/">', base))
        stage_site(cls.root / "app", cls.root / "next")
        next_release(cls.root / "next")
        # A control loads the same details module eagerly on the editor route.
        details, = (index.parent / "_immutable").glob("details-*.js")
        preload = f'<link rel="modulepreload" href="_immutable/{details.name}">'
        (index.parent / "eager.html").write_text(index.read_text().replace(base, base + preload))
        routes = [static_route(cls.root / "guide", "/", False), static_route(cls.root / "app", "/app", True),
                  {"path": "/api", "needs_proxy": True, "proxy_port": port, "preserve_path": True}]
        with patch("lib.nginx_config.get_ssl_cert_path", return_value=("/cert", "/key")):
            return generate_merged_nginx_config("example.com", routes, enable_https_redirect=False)

    def test_upgrade(self):
        url = f"http://127.0.0.1:{self.http_port}"
        for directory, mount in (("app", "/app"), ("next", "/app"), ("guide", "/")):
            result = check_output(str(self.root), output=directory, mount=mount, require_complete=True,
                                  previous="app" if directory == "next" else None)
            if directory == "next":
                self.assertEqual(result["comparison"]["immutable_checked"], 1)
                self.assertEqual(result["comparison"]["immutable_removed"], 2)
            self.assertTrue(result["ok"], result)
        next_files = artifact_hashes(str(self.root / "next"))
        self.assert_page("/unknown", 404, "Page missing")
        self.assert_page("/api/error", 418, '"path":"/api/error"')
        self.assert_page("/app/missing.js", 404, "404")
        report = check_site([url + "/", url + "/app/", url + "/app/details"], require_complete=True)
        self.assertTrue(report["ok"], report)
        runtime = _runtime("managed", None)
        self.assertIsNotNone(runtime, "Check the managed Chromium runtime first.")
        verify_playwright_release(Path(runtime["root"]), stable=True)
        subprocess.run([browser_node("managed", None), str(Path(__file__).with_suffix(".cjs").resolve()),
                        runtime["module"], url], env=_environment("managed"), cwd=self.root, timeout=80, check=True)
        for name, record in next_files.items():
            status, _, content = self.get("/app/" + name, https=False)
            self.assertEqual(status, 200)
            self.assertEqual(hashlib.sha256(content.encode()).hexdigest(), record["sha256"], name)


if __name__ == "__main__":
    if not nginx_fixture.AVAILABLE:
        raise SystemExit("Install Nginx with /etc/nginx/mime.types and OpenSSL to run this rehearsal.")
    unittest.main(module=None, argv=["web-rehearsal", "tests.browser.web_release", "tests.browser.page_measurement"],
                  verbosity=2)

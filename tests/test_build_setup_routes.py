"""Exercise conversion route preflight with rendered sites in a temporary target."""

from __future__ import annotations

import json
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from lib.builds import setup_routes as build_setup_routes
from lib.builds.selection import SSHEndpoint
from lib.nginx_config import generate_merged_nginx_config


class ConversionRouteTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.profile = root / "setup.json"
        self.operation = root / ".basaltwater-nginx-operation.json"
        available, enabled = root / "sites-available", root / "sites-enabled"
        available.mkdir()
        enabled.mkdir()
        self.site = available / "example_com"
        self.link = enabled / self.site.name
        self.endpoint = SSHEndpoint("target.example", "unused", "/private/key", "/private/pins", "deploy")
        for setting, value in (
            ("PERSISTENT_SETUP_CONFIG_FILE", self.profile),
            ("NGINX_SITES_AVAILABLE_DIR", available),
            ("NGINX_SITES_ENABLED_DIR", enabled),
        ):
            self.enterContext(patch.object(build_setup_routes, setting, str(value)))
        run = subprocess.run

        def probe(argv, **kwargs):
            self.assertIn("StrictHostKeyChecking=yes", argv)
            self.assertIn("IdentityAgent=none", argv)
            command = shlex.split(argv[-1])
            command[0] = sys.executable
            result = run(command, **kwargs)
            self.assertNotIn(b"fixture-secret", result.stdout)
            self.assertFalse(result.stderr)
            return result

        self.enterContext(patch.object(build_setup_routes.subprocess, "run", side_effect=probe))

    def check_routes(self, *paths):
        plans = [SimpleNamespace(deployment=dict(components=[dict(domain="example.com", path=path)]))
                 for path in paths]
        build_setup_routes.preflight_conversion_routes(self.endpoint, plans)

    def render_site(self, redirect):
        deployments = [
            dict(path="/", needs_proxy=False, serve_path="/var/www/fixture-secret"),
            dict(path="/api/", needs_proxy=True, backend_port=8080, preserve_path=True),
        ]
        with patch("lib.nginx_config.get_ssl_cert_path", return_value=("/tmp/cert", "/tmp/key")):
            return generate_merged_nginx_config("example.com", deployments, enable_https_redirect=redirect)

    def write_site(self, content):
        self.site.write_text(content, encoding="utf-8")
        self.site.chmod(0o644)

    def test_partial_cohort_refuses_and_complete_cohort_passes_for_both_origin_modes(self):
        self.link.symlink_to("../sites-available/example_com")
        for redirect in (False, True):
            with self.subTest(redirect=redirect):
                content = self.render_site(redirect)
                self.write_site(content)
                with self.assertRaisesRegex(ValueError, "enabled Nginx route example.com/api"):
                    self.check_routes("/")
                self.check_routes("/", "/api", "/new")
                self.assertEqual(self.site.read_text(encoding="utf-8"), content)
                self.assertTrue(self.link.is_symlink())

    def test_fresh_disabled_and_previously_converted_sites_allow_route_changes(self):
        self.check_routes("/")
        self.write_site(self.render_site(True))
        self.check_routes("/")  # An available file does not prove a route is enabled.
        self.link.symlink_to(self.site)
        self.profile.write_text(json.dumps({"artifact_deployments": True}), encoding="utf-8")
        self.profile.chmod(0o600)
        self.check_routes("/")

    def test_conflicting_unmanaged_site_and_unexpected_link_refuse(self):
        self.write_site("server { server_name example.com; # fixture-secret\n }")
        with self.assertRaisesRegex(ValueError, "unmanaged Nginx configuration for example.com"):
            self.check_routes("/")
        self.write_site(self.render_site(True))
        self.link.symlink_to("../elsewhere")
        with self.assertRaisesRegex(ValueError, "Cannot verify the existing Nginx routes for example.com"):
            self.check_routes("/")

    def test_unfinished_nginx_operation_refuses_before_delivery(self):
        self.operation.write_text("fixture-secret", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "unfinished Nginx operation"):
            self.check_routes("/")

"""Local rehearsals stage a single build and never need a network listener."""

from __future__ import annotations

import argparse
from contextlib import redirect_stdout
import hashlib
from io import StringIO
import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

from lib import manifest_rehearsal
from lib.manifest_init import add_project_manifest_subparser, run_project_manifest_command
from lib.manifest_rehearsal import rehearse
from lib.nginx_config import static_rehearsal_config
from lib.static_release import SnapshotLimits


_NGINX = shutil.which("nginx", path="/usr/sbin:/usr/bin:/sbin:/bin") and Path("/etc/nginx/mime.types").is_file()


@unittest.skipUnless(sys.platform.startswith("linux"), "requires descriptor-based Linux snapshots")
class RehearsalTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.site = self.root / "my output"
        self.site.mkdir()
        self.page = self.site / "index.html"
        self.page.write_text('<main>Welcome</main>')
        self.repository = str(self.root)

    def command(self, *options, code=0):
        parser = argparse.ArgumentParser()
        add_project_manifest_subparser(parser.add_subparsers())
        args = parser.parse_args(["manifest", "rehearse", self.repository, "--json", *options])
        with redirect_stdout(StringIO()) as stream:
            status = run_project_manifest_command(args)
        self.assertEqual(status, code, stream.getvalue())
        return json.loads(stream.getvalue())

    def test_private_config_does_not_inherit_host_routes_or_ports(self):
        config = static_rehearsal_config("/tmp/example", "/guide/", False)
        listeners = [line.strip() for line in config.splitlines() if line.strip().startswith("listen ")]
        self.assertEqual(listeners, ["listen unix:/tmp/example/http.sock;"])
        self.assertIn("alias /tmp/example/site/;", config)
        self.assertIn("gzip on;", config)
        for forbidden in ("proxy_pass", "/var/www", "sites-enabled", "ssl_certificate"):
            self.assertNotIn(forbidden, config)
        for path in ("/a;break", "/app/../private", "//other"):
            with self.assertRaises(ValueError):
                static_rehearsal_config("/tmp/example", path, False)

    def test_paths_are_validated_before_copying_or_serving(self):
        with patch.object(manifest_rehearsal, "snapshot_static_release") as snapshot:
            for page in ("/other", "/guide/../outside", "//example.com", "/guide/?q=hello", "/guide2/page"):
                result = self.command("--output", "my output", "--mount", "/guide", "--page", page, code=2)
                self.assertEqual(result["stage"], "selection")
            for path in ("../private", self.repository):
                self.assertEqual(self.command("--output", path, code=2)["issue"], "invalid_input")
            self.command("--component", "site", "--spa", code=2)
            self.command("--output", "my output", "--max-file-bytes", "-1", code=2)
            self.command("--output", "my output", *(["--page", "/"] * 20), code=2)
            snapshot.assert_not_called()

    def test_invalid_and_incomplete_builds_stop_before_nginx(self):
        self.page.write_text('<script src="missing.js"></script>')
        with patch.object(manifest_rehearsal, "_serve") as serve:
            result = self.command("--output", "my output", code=1)
            self.assertEqual(result["stage"], "output")
            self.assertEqual(result["build"]["findings"][0]["path"], "missing.js")
            with patch("lib.manifest_output._MAX_TEXT", 5):
                result = self.command("--output", "my output", code=1)
                self.assertEqual(result["issue"], "incomplete_coverage")
            self.page.write_text("ok")
            self.page.rename(self.site / "404.html")
            self.assertEqual(self.command("--output", "my output", code=1)["issue"], "missing_page")
            serve.assert_not_called()

    def test_snapshot_rejects_links_and_caps_size_depth_and_entries(self):
        with patch.object(manifest_rehearsal, "_serve") as serve:
            (self.site / "assets").mkdir()
            for limits in (SnapshotLimits(1, 2, 100), SnapshotLimits(10, 0, 100), SnapshotLimits(10, 2, 1)):
                with patch.object(manifest_rehearsal, "_LIMITS", limits):
                    self.assertEqual(self.command("--output", "my output", code=2)["stage"], "snapshot")
            (self.site / "private").symlink_to(self.root)
            self.assertEqual(self.command("--output", "my output", code=2)["stage"], "snapshot")
            (self.root / "linked").symlink_to(self.site)
            result = rehearse(self.repository, output="linked")
            self.assertFalse(result["ok"])
            self.assertEqual(result["stage"], "snapshot")
            serve.assert_not_called()

    def test_previous_and_size_limits_apply_before_starting_nginx(self):
        asset = self.site / "app.a35ce812.js"
        asset.write_text("before")
        shutil.copytree(self.site, self.root / "old")
        asset.write_text("after")
        with patch.object(manifest_rehearsal, "_serve") as serve:
            result = self.command("--output", "my output", "--previous", "old", "--max-total-bytes", "1",
                                  "--max-file-bytes", "10", code=1)
            self.assertEqual(result["stage"], "output")
            self.assertEqual([item["issue"] for item in result["build"]["findings"]],
                             ["immutable_changed", "output_too_large", "file_too_large"])
            self.assertEqual(result["build"]["comparison"]["change_bytes"], -1)
            serve.assert_not_called()

    def test_missing_nginx_keeps_build_evidence_and_removes_staging(self):
        with patch.object(manifest_rehearsal.shutil, "which", return_value=None), \
                patch.object(manifest_rehearsal, "inspect_output", wraps=manifest_rehearsal.inspect_output) as check:
            result = self.command("--output", "my output", code=1)
        self.assertEqual((result["issue"], result["stage"]), ("unavailable", "nginx"))
        self.assertTrue(result["build"]["ok"])
        self.assertFalse(check.call_args.args[0].snapshot.parent.exists())

    @unittest.skipUnless(_NGINX, "requires Nginx and its MIME table")
    def test_real_subpath_component_uses_a_frozen_snapshot_and_no_dns_or_tcp(self):
        (self.root / "basaltwater.json").write_text(json.dumps({"version": 1, "components": [
            {"name": "site", "type": "static", "domain": "example.com", "output": "public", "path": "/app",
             "spa": True, "build": "exit 1"}]}))
        self.page.write_text('<base href="/app/"><script type="module" src="editor.mjs"></script>'
                             '<img src="https://example.net/image.png">' + "x" * 2000)
        digest = hashlib.sha256(self.page.read_bytes()).hexdigest()
        (self.site / "editor.mjs").write_text("throw new Error('must not run')")
        self.site.rename(self.root / "public")
        check = manifest_rehearsal.check_site

        def after_snapshot(*args, **kwargs):
            (self.root / "public/index.html").write_text("later build")
            return check(*args, **kwargs)

        with patch("socket.create_connection", side_effect=AssertionError), \
                patch("socket.getaddrinfo", side_effect=AssertionError), \
                patch.object(manifest_rehearsal, "check_site", side_effect=after_snapshot) as delivery:
            result = self.command("--component", "site", "--page", "/app/items/123")
        self.assertEqual(result["entry_sha256"], digest)
        self.assertEqual(result["delivery"]["findings"], [])
        self.assertEqual([(page["url"], page["sha256"], page["assets"]) for page in result["delivery"]["pages"]],
                         [("/app/", digest, 1), ("/app/items/123", digest, 1)])
        self.assertFalse(Path(delivery.call_args.kwargs["unix_socket"]).parent.exists())
        self.assertNotIn("127.0.0.1", str(result))

    @unittest.skipUnless(_NGINX, "requires Nginx and its MIME table")
    def test_real_static_route_fails_missing_pages_and_bad_modules(self):
        flags = ("--output", "my output", "--mount", "/guide", "--page", "/guide/intro")
        result = self.command(*flags, code=1)
        self.assertEqual((result["stage"], result["issue"]), ("delivery", "page_unavailable"))
        self.assertTrue(self.command(*flags, "--spa")["ok"])
        self.page.write_text('<script type="module" src="plain.txt"></script>')
        (self.site / "plain.txt").write_text("console.log('ready')")
        self.assertEqual(self.command("--output", "my output", code=1)["issue"], "module_type")

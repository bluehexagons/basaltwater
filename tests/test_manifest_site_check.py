"""The site check reads real responses from a loopback server with scripted headers."""

from __future__ import annotations

import argparse
from contextlib import redirect_stdout
import gzip
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import StringIO
import json
import shutil
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from lib import manifest_site_check
from lib.manifest_init import add_project_manifest_subparser, run_project_manifest_command
from lib.manifest_site_check import check_site
from lib.manifest_output import check_output

YEAR = "public, max-age=31536000, immutable"


class SiteCheckTests(unittest.TestCase):
    def setUp(self):
        self.files: dict[str, tuple] = {}
        self.requests: list[str] = []
        test = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                test.requests.append(self.path)
                missing = test.files.get("missing", (404, "text/html", "no-cache", b"missing", {}))
                status, content_type, cache, body, extra = test.files.get(self.path, missing)
                if len(body) > 1400 and not extra.get("X-Plain"):
                    body, extra = gzip.compress(body), {**extra, "Content-Encoding": "gzip"}
                self.send_response(status)
                for name, value in {"Content-Type": content_type, "Cache-Control": cache,
                                    "Content-Length": str(len(body)), **extra}.items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.url = f"http://127.0.0.1:{server.server_port}"

    def serve(self, path, content="x", content_type="text/html", cache="no-cache", status=200, **extra):
        body = content if isinstance(content, bytes) else content.encode()
        self.files[path] = (status, content_type, cache, body, {key.replace("_", "-"): value for key, value in extra.items()})

    def findings(self, *paths):
        report = check_site([self.url + path for path in paths or ("/",)])
        return report, {item["issue"]: [url.removeprefix(self.url) for url in item["urls"]] for item in report["findings"]}

    def test_healthy_site_covers_every_file_type_once(self):
        self.serve("/", """<link rel="stylesheet" href="/_immutable/index-LrbcCwLD.css"><script src="_immutable/app-Q7PA27VF.js"></script>
            <img src="/_immutable/a b.small-0123456789ab.webp" srcset="/_immutable/a%20b.small-0123456789ab.webp 1x, /_immutable/large-0123456789ab.webp 2x">
            <img src="data:image/png;base64,AAAA"><script src="https://cdn.example.com/other.js"></script><a href="/unrelated">x</a>""")
        self.serve("/_immutable/index-LrbcCwLD.css", "@font-face{src:url('font-D0L6pB-I.woff2')}"
                   'a{mask:url(#edge);background:url("data:image/svg+xml,<rect filter=\'url(%23grain)\'/>")}' + " " * 2000, "text/css", YEAR)
        for name, kind in (("app-Q7PA27VF.js", "text/javascript"), ("font-D0L6pB-I.woff2", "font/woff2"),
                           ("a%20b.small-0123456789ab.webp", "image/webp"), ("large-0123456789ab.webp", "image/webp")):
            self.serve(f"/_immutable/{name}", "x", kind, YEAR)
        self.serve("/other", '<script src="/_immutable/app-Q7PA27VF.js"></script>')
        report, findings = self.findings("/", "/other")
        self.assertEqual(findings, {})
        self.assertTrue(report["ok"])
        self.assertTrue(report["coverage_complete"])
        self.assertEqual([page["assets"] for page in report["pages"]], [5, 1])
        self.assertEqual([page["rechecked"] for page in report["pages"]], [0, 0])
        probes = [path for path in self.requests if path.startswith("/_immutable/check-")]
        self.assertEqual(len(probes), 1)
        self.assertEqual(len(self.requests), len(set(self.requests)))

    def test_page_identity_uses_original_bytes_including_non_utf8_and_gzip(self):
        page = b"<h1>Build one</h1>" + b"\xff" * 2000
        digest = hashlib.sha256(page).hexdigest()
        self.serve("/", page)
        self.serve("/other", b"second")
        report = check_site([self.url, self.url + "/other"], expect_sha256=digest.upper())
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["pages"][0]["sha256"], digest)
        self.assertNotEqual(report["pages"][1]["sha256"], digest)
        self.serve("/", page + b"changed")
        report = check_site([self.url], expect_sha256=digest)
        self.assertEqual(report["issue"], "page_mismatch")
        self.assertNotEqual(report["pages"][0]["sha256"], digest)

    def test_invalid_digest_and_incomplete_gzip_cannot_verify_an_entry(self):
        with self.assertRaises(ValueError):
            check_site([self.url], expect_sha256="short")
        self.assertFalse(self.requests)
        self.serve("/", gzip.compress(b"test")[:-4], Content_Encoding="gzip")
        with self.assertRaisesRegex(manifest_site_check.SiteCheckError, "gzip"):
            check_site([self.url], expect_sha256=hashlib.sha256(b"test").hexdigest())

    def test_policy_problems_name_the_affected_files(self):
        self.serve("/", """<link rel="stylesheet" href="/assets/index-LrbcCwLD.css"><link rel="icon" href="/icon.png">
            <script src="/gone.js"></script><script src="/assets/large.js"></script>""", cache="public, max-age=14400")
        self.serve("/assets/index-LrbcCwLD.css", "a{}", "text/css")
        self.serve("/icon.png", "x", "image/png", "max-age=31536000")
        self.serve("/assets/large.js", "x" * 5000, "application/javascript", X_Plain="1")
        report, findings = self.findings()
        self.assertEqual(findings, {
            "asset_unavailable": ["/gone.js"], "page_kept": ["/"], "fixed_name_kept": ["/icon.png"],
            "fingerprint_rechecked": ["/assets/index-LrbcCwLD.css"], "uncompressed": ["/assets/large.js"],
        })
        self.assertFalse(report["ok"])
        self.assertEqual(report["issue"], "asset_unavailable")
        self.assertEqual(report["pages"][0]["rechecked"], 2)

    def test_a_content_hash_in_the_query_may_be_kept(self):
        self.serve("/", """<link rel="stylesheet" href="/style.css?v=935aa2b04c"><script src="/app.js?v=12&h=0A1B2C3D"></script>
            <img src="/a.png?v=20261228"><img src="/b.png?size=large"><img src="/c.png">""")
        for name, kind in (("style.css?v=935aa2b04c", "text/css"), ("app.js?v=12&h=0A1B2C3D", "text/javascript"),
                           ("a.png?v=20261228", "image/png"), ("b.png?size=large", "image/png"), ("c.png", "image/png")):
            self.serve("/" + name, "x", kind, "max-age=2678400")
        _, findings = self.findings()
        self.assertEqual(findings, {"fixed_name_kept": ["/a.png?v=20261228", "/b.png?size=large", "/c.png"]})

    def test_warnings_alone_pass(self):
        self.serve("/", '<script src="/assets/index-LrbcCwLD.js"></script>')
        self.serve("/assets/index-LrbcCwLD.js", "x", "text/javascript")
        report, findings = self.findings()
        self.assertEqual(list(findings), ["fingerprint_rechecked"])
        self.assertTrue(report["ok"])

    def test_checks_quoted_imports_and_srcset_urls_with_commas(self):
        self.serve("/", '<link rel="stylesheet" href="/theme.css">'
                   '<img srcset="data:image/gif;base64,AAAA 1x, /a,b.webp 2x, /other.webp">'
                   '<video poster="/poster.webp"></video>')
        self.serve("/theme.css", '/* url(/old.png) */ @import "/imported.css"; '
                   "@import '/missing.css'; .title::before{content:'url(/text.png)'}", "text/css")
        self.serve("/imported.css", 'body{background:url(/nested.webp)}', "text/css")
        for path in ("/a,b.webp", "/other.webp", "/nested.webp", "/poster.webp"):
            self.serve(path, "x", "image/webp")
        report, findings = self.findings()
        self.assertEqual(findings, {"asset_unavailable": ["/missing.css"]})
        self.assertEqual(report["pages"][0]["assets"], 7)

    def test_success_status_does_not_hide_html_served_in_place_of_an_asset(self):
        self.serve("/", '<script src="/module"></script><link rel="preload" as="fetch" href="/partial.html">'
                   '<link rel="stylesheet" href="/style.css">')
        self.serve("/module", "<!doctype html><title>Home</title>")
        self.serve("/style.css", "<!doctype html><title>Missing</title>")
        report, findings = self.findings()
        self.assertFalse(report["ok"])
        self.assertEqual(findings, {"asset_served_as_html": ["/module", "/style.css"]})

    def test_resource_types_survive_shared_fetches_and_css_imports(self):
        self.serve("/", '<link rel="preload" as="script" href="/app"><link rel="stylesheet" href="/sheet">')
        self.serve("/sheet", '@import url("theme");', "text/css")
        self.serve("/other", '<script type="module" src="/app"></script>')
        for broken in (True, False):
            self.requests.clear()
            self.serve("/app", "x", "text/plain" if broken else "application/javascript; charset=utf-8")
            self.serve("/theme", "x", "text/plain" if broken else "text/css")
            report, issues = self.findings("/", "/other")
            self.assertEqual(issues, {"module_type": ["/app"], "stylesheet_type": ["/theme"]} if broken else {})
            self.assertEqual(report["ok"], not broken)
            self.assertEqual(self.requests.count("/app"), 1)

    def test_check_missing_scripts_for_each_mount_in_either_order(self):
        self.serve("/docs/", "docs")
        self.serve("/app/", "app")
        self.serve("/app/_immutable/check-1234.js", "fallback")
        with patch.object(manifest_site_check.secrets, "token_hex", return_value="1234"):
            for paths in (("/docs/", "/app/"), ("/app/", "/docs/")):
                _, findings = self.findings(*paths)
                self.assertEqual(findings, {"missing_file_served": ["/app/_immutable/check-1234.js"]})

    def test_missing_code_must_stay_missing(self):
        self.serve("/", "home")
        for answer, issue in (((200, "text/html", "no-cache", b"home", {}), "missing_file_served"),
                              ((404, "text/html", YEAR, b"missing", {}), "missing_file_kept")):
            self.files["missing"] = answer
            report, findings = self.findings()
            self.assertEqual(list(findings), [issue])
            self.assertFalse(report["ok"])

    def test_cloudflare_gets_a_second_request_before_a_miss_counts(self):
        self.serve("/", '<script src="/_immutable/a-Q7PA27VF.js"></script><script src="/_immutable/b-Q7PA27VF.js"></script>')
        self.serve("/_immutable/a-Q7PA27VF.js", "x", "text/javascript", YEAR, CF_Cache_Status="DYNAMIC")
        self.serve("/_immutable/b-Q7PA27VF.js", "x", "text/javascript", YEAR, CF_Cache_Status="HIT")
        _, findings = self.findings()
        self.assertEqual(findings, {"edge_not_cached": ["/_immutable/a-Q7PA27VF.js"]})
        self.assertEqual(self.requests.count("/_immutable/a-Q7PA27VF.js"), 2)
        self.assertEqual(self.requests.count("/_immutable/b-Q7PA27VF.js"), 1)

    def test_redirects_and_non_html_are_reported_without_following(self):
        self.serve("/old", status=301, Location="https://www.example.com/")
        self.serve("/data", "{}", "application/json")
        report, findings = self.findings("/old", "/data")
        self.assertEqual(findings, {"page_unavailable": ["/old", "/data"]})
        self.assertEqual(report["pages"][0]["redirect"], "https://www.example.com/")
        self.assertEqual(self.requests, ["/old", "/data"])

    def test_an_unavailable_first_page_does_not_hide_the_missing_file_check(self):
        self.serve("/", "home")
        self.files["missing"] = (200, "text/html", "no-cache", b"home", {})
        self.serve("/old", status=301, Location="/")
        self.assertEqual(list(self.findings("/old", "/")[1]), ["page_unavailable", "missing_file_served"])

    def test_addresses_are_compared_like_a_browser(self):
        origin = manifest_site_check._parse_url("https://WWW.Example.com:443/guide")[0]
        site = manifest_site_check._Site(origin, None, {})
        self.assertEqual(origin, "https://www.example.com")
        self.assertEqual(site.local(["https://www.example.com/a.js", "//WWW.example.com/b.js", "c.js", "http://www.example.com/d.js",
                                     "https://www.example.com:8443/e.js", "https://www.example.com:bad/f.js", "", "#edge"],
                                    origin + "/guide/"), ["/a.js", "/b.js", "/guide/c.js"])
        self.assertEqual(manifest_site_check._parse_url("http://[::1]:8080/")[0], "http://[::1]:8080")

    def test_godot_engine_and_game_files_are_checked(self):
        page = '<script src="index.js"></script><script>const GODOT_CONFIG = {"fileSizes":%s,"args":[]};</script>'
        self.serve("/play/", page % '{"index.pck":9,"index.wasm":9,"big.pck":999999999}')
        self.serve("/play/index.js", "x", "text/javascript")
        self.serve("/play/index.wasm", "x", "application/wasm")
        report, _ = self.findings("/play/")
        self.assertEqual(report["findings"][0]["urls"], [self.url + "/play/index.pck"])
        self.assertEqual((report["pages"][0]["assets"], report["assets_skipped"]), (3, 1))
        for sizes in ("[1]", "{broken", '{"index.pck":"9"}'):
            self.serve("/play/", page % sizes)
            self.assertTrue(self.findings("/play/")[0]["ok"], sizes)

    def test_coverage_limits_are_visible(self):
        self.serve("/", "".join(f'<img src="/{number}.png">' for number in range(5)))
        for number in range(5):
            self.serve(f"/{number}.png", "x", "image/png")
        with patch.object(manifest_site_check, "MAX_ASSETS", 3):
            report, _ = self.findings()
            self.assertTrue(report["ok"])
            strict = check_site([self.url], require_complete=True)
            self.assertEqual(strict["issue"], "incomplete_coverage")
        self.assertEqual((report["assets_skipped"], report["coverage_complete"]), (2, False))
        self.assertEqual(report["pages"][0]["assets"], 3)

    def test_digests_are_told_apart_from_words_and_dates(self):
        for name in ("index-LrbcCwLD.css", "basic-400-D0L6pB-I.woff2", "entry-Q7PA27VF.js", "main.3f2a9c1b.js", "7f.3f2a9c1b.chunk.js"):
            self.assertTrue(manifest_site_check._fingerprinted(f"/assets/{name}?v=1"), name)
        for name in ("my-photo-12.png", "trip-20260516.jpg", "my-Photo-12.png", "end-of-blackjack.html", "IMG-IMG_2023.jpg",
                     "fira-latin-400-normal.woff2", "app.js", "x.LrbcCwLDx.js"):
            self.assertFalse(manifest_site_check._fingerprinted(f"/assets/{name}"), name)
        self.assertTrue(manifest_site_check._fingerprinted("/site/_immutable/chunk-NQUEKJBD.wasm"))
        self.assertTrue(manifest_site_check._fingerprinted("/site/_next/static/app.js"))
        self.assertFalse(manifest_site_check._fingerprinted("/site/_immutable/app.js"))

    def test_command_reports_input_time_and_server_failures(self):
        parser = argparse.ArgumentParser()
        add_project_manifest_subparser(parser.add_subparsers())

        def command(*arguments):
            with redirect_stdout(StringIO()) as output:
                code = run_project_manifest_command(parser.parse_args(["manifest", "check-site", *arguments]))
            return code, output.getvalue()

        for url in ("http://example.com/", "https://user:secret@example.com/", "file:///etc/passwd", "https://example.com/#top"):
            code, output = command(url, "--json")
            self.assertEqual((code, json.loads(output)["issue"]), (2, "invalid_input"), url)
            self.assertNotIn("secret", output)
        self.assertEqual(command(self.url, "--timeout", "0", "--json")[0], 2)
        self.assertEqual(self.requests, [])
        with patch.object(manifest_site_check.time, "monotonic", side_effect=[0, 61]):
            self.assertEqual(command(self.url, "--json")[0], 124)
        self.serve("/", "x", Content_Encoding="br")
        code, output = command(self.url, "--json")
        self.assertEqual((code, json.loads(output)["issue"]), (1, "operation_failed"))
        self.serve("/", '<script src="/gone.js"></script>')
        code, output = command(self.url)
        self.assertEqual(code, 1)
        self.assertIn("Error: Page refers to a file that did not return status 200 (1)\n  " + self.url + "/gone.js", output)
        self.assertEqual(output.splitlines()[-1],
                         f"Failed: Page refers to a file that did not return status 200: {self.url}/gone.js")
        self.serve("/", '<script src="/gone.js"></script><img src="/lost.png">')
        self.assertTrue(command(self.url)[1].endswith("/gone.js and 1 more\n"))
        with patch.object(manifest_site_check._Origin, "_get", side_effect=OSError("No route")):
            self.assertIn("Error: No route (/guide)", command(self.url + "/guide")[1])
        self.serve("/", "x")
        self.assertIn("No delivery problems found.", command(self.url)[1])


class OutputTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.site = self.root / "dist"
        self.site.mkdir()
        self.page = self.site / "index.html"
        self.page.write_text('<img src="photo.png">')
        (self.site / "photo.png").touch()

    def check(self, **options):
        return check_output(str(self.root), output="dist", **options)

    def test_offline_component_resolves_local_sources_and_reports_sibling_routes(self):
        (self.root / "basaltwater.json").write_text(json.dumps({"version": 1, "components": [
            {"name": "guide", "type": "static", "path": "/docs", "domain": "example.com", "output": "dist"}]}))
        self.page.write_text('<base href="/docs/"><img srcset="photo.png 1x, Photo.png?v=1 2x">'
                             '<link rel="stylesheet" href="main.css"><script src="/shared.js"></script>'
                             '<img src="https://example.com/missing"><style>b{background:url(photo.png)}</style>')
        (self.site / "main.css").write_text('@import "sub/theme.css";')
        (self.site / "sub").mkdir()
        (self.site / "sub/theme.css").write_text('@import "../main.css";a{background:url(../lost%20image.png)}')
        with patch("socket.create_connection", side_effect=AssertionError):
            result = check_output(str(self.root), component="guide")
        self.assertEqual(result["mount"], "/docs/")
        self.assertFalse(result["ok"])
        self.assertEqual([(i["source"], i["issue"], i["path"]) for i in result["findings"]], [
            ("index.html", "wrong_case", "Photo.png"), ("index.html", "outside_mount", "/shared.js"),
            ("sub/theme.css", "missing_asset", "lost image.png")])
        self.assertIn("photo.png", result["findings"][0]["remediation"])
        self.page.write_text(self.page.read_text().replace("Photo.png", "photo.png").replace('/docs/', './'))
        (self.site / "lost image.png").touch()
        self.assertTrue(self.check(mount="/docs", require_complete=True)["ok"])

    def test_frame_entries_are_resolved_without_treating_scripts_as_pages(self):
        (self.site / "demo").mkdir()
        (self.site / "demo/index.htm").touch()
        (self.site / "about.html").touch()
        self.page.write_text('<iframe src="/docs/"></iframe><iframe src="demo/"></iframe>'
                             '<iframe src="about"></iframe><script src="demo/"></script>'
                             '<style>body { background:url(photo.png) }</style><p>url(ignored)</p>')
        report = self.check(mount="/docs")
        self.assertEqual(report["references_checked"], 5)
        self.assertEqual([i["path"] for i in report["findings"]], ["demo"])

    def test_spa_fallback_needs_its_own_entry(self):
        (self.root / "basaltwater.json").write_text(json.dumps({"version": 1, "components": [
            {"name": "site", "type": "static", "path": "/", "domain": "example.com", "output": "dist", "spa": True}]}))
        self.page.rename(self.site / "404.html")
        report = check_output(str(self.root), component="site")
        self.assertEqual(report["findings"][0]["issue"], "missing_page")
        self.assertTrue(self.check()["ok"])

    def test_compare_immutable_bytes_using_the_deployment_rules(self):
        for name in ("_immutable/editor-Q7PA27VF.js", "main.3f2a9c1b.js", "_next/static/icon.svg",
                     "fixed.js", "photo-20240115.jpg", "app-Q7PA27VF.js"):
            path = self.site / name
            path.parent.mkdir(exist_ok=True, parents=True)
            path.write_bytes(b"v1")
        shutil.copytree(self.site, self.root / "old")
        for name in ("fixed.js", "photo-20240115.jpg", "app-Q7PA27VF.js"):
            (self.site / name).write_bytes(b"v2")
        stable = self.check(previous="old")
        self.assertTrue(stable["ok"])
        self.assertEqual(stable["comparison"]["immutable_checked"], 3)
        for name in ("_immutable/editor-Q7PA27VF.js", "main.3f2a9c1b.js", "_next/static/icon.svg"):
            (self.site / name).write_bytes(b"v2")
        broken = self.check(previous="old")
        self.assertFalse(broken["ok"])
        self.assertEqual(broken["comparison"]["immutable_changed"], 3)
        self.assertEqual({f["issue"] for f in broken["findings"]}, {"immutable_changed"})
        self.assertEqual(broken["comparison"]["change_bytes"], 0)
        (self.site / "main.3f2a9c1b.js").rename(self.site / "main.67db12a0.js")
        (self.site / "_immutable/editor-Q7PA27VF.js").unlink()
        (self.site / "_next/static/icon.svg").write_bytes(b"v1")
        fixed = self.check(previous="old")
        self.assertTrue(fixed["ok"])
        self.assertEqual(fixed["comparison"]["immutable_removed"], 2)
        self.assertEqual(fixed["comparison"]["change_bytes"], -2)

    def test_previous_uses_the_mounted_url_and_is_bounded(self):
        (self.site / "file.js").write_bytes(b"v2")
        old = self.root / "old"
        shutil.copytree(self.site, old)
        (old / "file.js").write_bytes(b"v1")
        report = self.check(previous="old", mount="/_next/static")
        self.assertEqual(report["findings"][0]["path"], "file.js")
        self.assertTrue(self.check(previous="old", mount="/static")["ok"])
        with patch("lib.manifest_output._MAX_HASH_BYTES", 1), self.assertRaisesRegex(ValueError, "comparison limit"):
            self.check(previous="old", mount="/_next/static")
        for value in ("dist", "./dist/", "dist/nested", ".", "../old", str(old)):
            with self.assertRaises(ValueError):
                self.check(previous=value)
        (old / "unsafe").symlink_to(self.page)
        with self.assertRaises(ValueError):
            self.check(previous="old")

    def test_limits_include_unreferenced_assets_and_allow_exact_sizes(self):
        body = b"\xef\xbb\xbf<html>Example</html>"
        self.page.write_bytes(body)
        self.assertEqual(self.check()["entry_sha256"], hashlib.sha256(body).hexdigest())
        (self.site / "extra.bin").write_bytes(b"x" * 100)
        size = len(body) + 100
        passing = self.check(max_total_bytes=size, max_file_bytes=100)
        self.assertTrue(passing["ok"])
        self.assertEqual(passing["total_bytes"], size)
        failing = self.check(max_total_bytes=size - 1, max_file_bytes=99)
        self.assertEqual([f["issue"] for f in failing["findings"]], ["output_too_large", "file_too_large"])
        self.assertEqual(failing["findings"][1]["path"], "extra.bin")
        for invalid in (-1, False, "1"):
            with self.assertRaises(ValueError):
                self.check(max_total_bytes=invalid)
        with patch("lib.manifest_output._MAX_TEXT", 1):
            report = self.check(max_total_bytes=size)
            self.assertIsNone(report["entry_sha256"])
            self.assertEqual(report["total_bytes"], size)

    def test_output_bounds_and_symlinks(self):
        self.assertTrue(self.check()["ok"])
        with patch("lib.manifest_output._MAX_TEXT", 4):
            self.assertEqual(self.check()["skipped"], ["index.html"])
            self.assertEqual(self.check(require_complete=True)["issue"], "incomplete_coverage")
        for output in ("../", str(self.site)):
            with self.assertRaises(ValueError):
                check_output(str(self.root), output=output)
        (self.site / "link").symlink_to(self.root)
        with self.assertRaises(ValueError):
            self.check()
        with self.assertRaises((ValueError, OSError)):
            check_output(str(self.root), output="dist/link/dist")

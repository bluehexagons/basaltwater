"""Fast browser-harness safeguards and first-party favicon regressions."""

from __future__ import annotations

import base64
from contextlib import redirect_stderr, redirect_stdout
import fcntl
import http.client
from io import StringIO
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
from http.server import ThreadingHTTPServer

from common.service_tools.device_pairing_service import PairingRequestHandler, PairingState
from common.service_tools.privilege_approval import ApprovalServer
from lib.agent import browser_test_runs
from lib.privilege_auth import password_record
from lib.setup_directories import directory_fd
from scripts import check_panel_vm, run_browser_tests
from tests.browser import fixtures


PLAYWRIGHT_VERSION = "1.2.3"


class InstalledPanelChecks(unittest.TestCase):
    def test_password_is_private_bounded_and_single_line(self):
        with tempfile.TemporaryDirectory() as directory:
            password = Path(directory) / "login"
            password.write_text(" sample password \r\n")
            password.chmod(0o600)
            self.assertEqual(check_panel_vm.read_password(password), " sample password ")
            alias = password.with_suffix(".link")
            alias.symlink_to(password)
            with self.assertRaises(OSError):
                check_panel_vm.read_password(alias)
            password.chmod(0o640)
            with self.assertRaises(ValueError):
                check_panel_vm.read_password(password)
            password.chmod(0o600)
            for value in ("", "first\nsecond", "x" * 4097):
                password.write_text(value)
                with self.assertRaises(ValueError):
                    check_panel_vm.read_password(password)

    def test_check_uses_stdin_for_credentials_and_defaults_to_dashboard_and_inspection(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"CI": ""}):
            ca, password = Path(directory) / "ca.crt", Path(directory) / "login"
            ca.touch()
            password.write_text("sample-password")
            password.chmod(0o600)
            args = ["192.0.2.10", "tester", "--ca", str(ca), "--password-file", str(password)]
            with patch.object(check_panel_vm, "_runtime", return_value={"root": directory, "module": directory}), \
                    patch.object(check_panel_vm, "verify_playwright_release"), \
                    patch.object(check_panel_vm, "browser_node", return_value="node"), \
                    patch.object(check_panel_vm.subprocess, "run", return_value=Mock(returncode=0)) as launch:
                self.assertEqual(check_panel_vm.main(args), 0)
            config = json.loads(launch.call_args.kwargs["input"])
            self.assertEqual(config["password"], "sample-password")
            self.assertFalse(config["publishing"])
            self.assertNotIn("sample-password", str(launch.call_args.args))
            self.assertNotIn("sample-password", str(launch.call_args.kwargs["env"]))
            self.assertFalse(Path(launch.call_args.kwargs["env"]["HOME"]).exists())


class BrowserHarnessSafeguards(unittest.TestCase):
    def test_ci_refuses_browser_work_before_any_runtime_probe(self) -> None:
        with patch.dict(os.environ, {"CI": "true"}), patch.object(run_browser_tests, "_runtime") as runtime, redirect_stderr(StringIO()):
            with self.assertRaises(SystemExit) as error:
                run_browser_tests.main([])
        self.assertEqual(error.exception.code, 2)
        runtime.assert_not_called()

    def test_mismatched_runtime_never_downloads_or_launches(self) -> None:
        with patch.dict(os.environ, {"CI": ""}), patch.object(run_browser_tests, "_runtime", return_value={"version": "1.2.3-alpha"}), \
                patch.object(run_browser_tests.subprocess, "Popen") as process, redirect_stderr(StringIO()):
            self.assertEqual(run_browser_tests.main([]), 1)
        process.assert_not_called()

    def test_unreviewed_guacamole_script_never_launches(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            asset = Path(directory) / "all.js"
            asset.write_text("unreviewed code")
            (Path(directory) / "package.json").write_text('{"name":"playwright"}')
            with patch.dict(os.environ, {"CI": ""}), \
                    patch.object(run_browser_tests, "_runtime", return_value={"version": PLAYWRIGHT_VERSION, "module": directory}), \
                    patch.object(run_browser_tests, "browser_node", return_value="/tools/node"), \
                    patch.object(run_browser_tests.shutil, "which", return_value="/tools/existing"), \
                    patch.object(run_browser_tests.subprocess, "Popen") as process, redirect_stderr(StringIO()):
                self.assertEqual(run_browser_tests.main(["--context", "project", "--guacamole-assets", str(asset)]), 1)
            process.assert_not_called()

    def test_fixture_starts_with_empty_private_directory_and_separate_scratch(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / "package.json").write_text('{"name":"playwright"}')
        runtime = {"version": PLAYWRIGHT_VERSION, "module": str(root)}

        def inspect_launch(command, *, env, **_kwargs):
            fixture = Path(command[-1])
            scratch = Path(env["TMPDIR"])
            self.assertEqual(fixture.stat().st_mode & 0o777, 0o700)
            self.assertEqual(list(fixture.iterdir()), [])
            self.assertEqual(scratch.parent, fixture.parent)
            self.assertNotEqual(scratch, fixture)
            self.assertEqual(scratch.stat().st_mode & 0o777, 0o700)
            raise OSError("fixture launch stopped by test")

        with (
            patch.dict(os.environ, {"CI": "", "TMPDIR": str(root)}),
            patch.object(Path, "home", return_value=root),
            patch.object(run_browser_tests.os, "umask"),
            patch.object(run_browser_tests, "RELEASE", str(root)),
            patch.object(run_browser_tests, "_runtime", return_value=runtime),
            patch.object(run_browser_tests, "browser_node", return_value="/tools/node"),
            patch.object(run_browser_tests.shutil, "which", return_value="/tools/existing"),
            patch.object(run_browser_tests.subprocess, "Popen", side_effect=inspect_launch) as process,
            redirect_stderr(StringIO()) as errors,
            redirect_stdout(StringIO()),
        ):
            self.assertEqual(run_browser_tests.main(["--context", "project"]), 1)
        process.assert_called_once()
        self.assertIn("fixture launch stopped by test", errors.getvalue())

    def test_completion_marker_is_published_after_fixture_teardown(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / "package.json").write_text('{"name":"playwright"}')
        runtime = {"version": PLAYWRIGHT_VERSION, "module": str(root), "cli": "/tools/playwright"}
        events = []

        def launch(command, **_kwargs):
            (Path(command[-1]) / "fixture.json").touch()
            return Mock(wait=Mock(side_effect=lambda *_: events.append("stopped")))

        def complete(output):
            self.assertTrue((output / "summary.json").is_file())
            events.append("completed")
            browser_test_runs.mark_complete(output)

        with (
            patch.dict(os.environ, {"CI": "", "TMPDIR": str(root)}),
            patch.object(Path, "home", return_value=root),
            patch.object(run_browser_tests.os, "umask"),
            patch.object(run_browser_tests, "RELEASE", str(root)),
            patch.object(run_browser_tests, "_runtime", return_value=runtime),
            patch.object(run_browser_tests, "_environment", return_value={}),
            patch.object(run_browser_tests, "browser_node", return_value="/tools/node"),
            patch.object(run_browser_tests.shutil, "which", return_value="/tools/existing"),
            patch.object(run_browser_tests.subprocess, "Popen", side_effect=launch),
            patch.object(run_browser_tests, "run", return_value=Mock(returncode=1)),
            patch.object(run_browser_tests, "mark_complete", side_effect=complete),
            redirect_stderr(StringIO()), redirect_stdout(StringIO()),
        ):
            self.assertEqual(run_browser_tests.main(["--context", "project"]), 1)
        self.assertEqual(events, ["stopped", "completed"])


class BrowserRunRetentionTests(unittest.TestCase):
    now = 2_000_000_000

    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.evidence = self.home / browser_test_runs.BROWSER_TEST_RUNS
        self.evidence.mkdir(mode=0o700, parents=True)

    def saved(self, name, age, *, complete=True):
        path = self.evidence / name
        path.mkdir(mode=0o700)
        (path / "summary.json").touch()
        if complete:
            browser_test_runs.mark_complete(path)
        for entry in [*path.iterdir(), path]:
            os.utime(entry, (self.now - age * 86400,) * 2)
        return path

    def clean(self, *, dry_run=False, busy=lambda _path: False):
        return browser_test_runs.clean_browser_test_runs(self.home, dry_run=dry_run, now=self.now, busy=busy)

    def test_keeps_newest_ten_even_if_all_completed_runs_are_old(self):
        runs = [self.saved(f"run-{index:08d}", 20 + index) for index in range(12)]
        self.assertEqual(self.clean(dry_run=True)["selected"], 2)
        self.assertTrue(all(path.is_dir() for path in runs))
        self.assertEqual(self.clean(), {"selected": 2, "deferred": 0, "failures": []})
        self.assertTrue(all(path.is_dir() for path in runs[:10]))
        self.assertFalse(any(path.exists() for path in runs[10:]))

    def test_runs_on_a_data_disk_expire_but_remote_and_nested_mounts_are_kept(self):
        for index in range(11):
            self.saved(f"run-{index:08d}", 20 + index)
        oldest, local = str(self.evidence / "run-00000010"), {"/": "ext4"}
        for mounts, report in (
            (local | {str(self.evidence): "nfs4"}, {"selected": 0, "deferred": 0}),
            (local | {str(self.evidence): "ext4", oldest: "ext4"}, {"selected": 0, "deferred": 0}),
            (local | {str(self.evidence): "ext4"}, {"selected": 1, "deferred": 0}),
        ):
            with self.subTest(mounts=mounts), patch.object(browser_test_runs, "_mounts", return_value=mounts):
                result = self.clean()
                self.assertEqual({key: result[key] for key in report}, report)
                self.assertEqual(bool(result["failures"]), "nfs4" in mounts.values())
        self.assertFalse(Path(oldest).exists())

    def test_preserves_recent_busy_incomplete_linked_and_renamed_runs(self):
        recent = [self.saved(f"run-{index:08d}", 13) for index in range(12)]
        expired = self.saved("run-expired0", 30)
        active = self.saved("run-active00", 31)
        modified = self.saved("run-modified", 32)
        (modified / "new-trace").touch()
        os.utime(modified / "new-trace", (self.now, self.now))
        legacy = self.saved("run-legacy00", 90, complete=False)
        renamed = self.saved("run-original", 91)
        kept = renamed.with_name("run-renamed0")
        renamed.rename(kept)
        linked = self.evidence / "run-symlink0"
        linked.symlink_to(active, target_is_directory=True)

        report = self.clean(busy=lambda path: path == str(active))
        self.assertEqual(report, {"selected": 1, "deferred": 2, "failures": []})
        self.assertFalse(expired.exists())
        self.assertTrue(all(path.is_dir() for path in [*recent, active, modified, legacy, kept, linked]))

    def test_cleaners_serialize_and_recheck_entry_identity(self):
        for index in range(10):
            self.saved(f"run-{index:08d}", 13)
        candidate = self.saved("run-expired0", 30)
        with directory_fd(str(self.evidence)) as fd:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(self.clean(), {"selected": 0, "deferred": 1, "failures": []})
        self.assertTrue(candidate.is_dir())

        def replace(path):
            candidate.rename(candidate.with_name("retained-original"))
            Path(path).mkdir(mode=0o700)
            return False

        report = self.clean(busy=replace)
        self.assertEqual(report["selected"], 0)
        self.assertEqual(len(report["failures"]), 1)
        self.assertTrue(candidate.is_dir())
        self.assertTrue(candidate.with_name("retained-original").joinpath("summary.json").is_file())


class BrowserQualificationReports(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def report(self, *, firefox_status: str = "passed", guacamole_status: str = "passed", versions: bool = True) -> None:
        specs = []
        for title in ("panel form", "Guacamole boundary"):
            tests = []
            for engine in ("chromium", "firefox"):
                status = guacamole_status if title.startswith("Guacamole") else firefox_status if engine == "firefox" else "passed"
                details = {"engine": engine, "browser_version": "153.0" if engine == "firefox" else "152.0",
                           "playwright_version": PLAYWRIGHT_VERSION}
                attachments = [{"name": "browser-context", "body": base64.b64encode(json.dumps(details).encode()).decode()}] if versions else []
                tests.append({"projectName": engine, "expectedStatus": "passed", "status": "expected" if status == "passed" else status,
                              "results": [{"status": status, "attachments": attachments}]})
            specs.append({"title": title, "tests": tests})
        (self.directory / "results.json").write_text(json.dumps({"errors": [], "suites": [{"suites": [{"specs": specs}]}]}))

    def summarize(self, *, guacamole_available: bool = True, returncode: int = 0) -> dict:
        return run_browser_tests.summarize_results(self.directory, engines=["chromium", "firefox"],
            playwright_version=PLAYWRIGHT_VERSION, context="managed",
            returncode=returncode, guacamole_available=guacamole_available)

    def test_completed_report_preserves_versions_and_each_engine_outcome(self) -> None:
        self.report()
        summary = self.summarize()
        self.assertEqual(summary["exit_code"], 0)
        self.assertEqual(summary["outcomes"]["firefox"]["browser_versions"], ["153.0"])
        for engine in summary["outcomes"].values():
            self.assertTrue(engine["application_tested"])
            self.assertEqual(engine["first_party"], {"status": "passed", "counts": {"passed": 1}})
            self.assertEqual(engine["guacamole"]["status"], "passed")

    def test_missing_or_invalid_report_never_qualifies_a_zero_exit_code(self) -> None:
        for content in (None, "{", "[]", '{"suites":[]}'):
            with self.subTest(content=content):
                if content is not None:
                    (self.directory / "results.json").write_text(content)
                summary = self.summarize()
                self.assertEqual(summary["exit_code"], 1)
                self.assertTrue(all(not item["application_tested"] for item in summary["outcomes"].values()))

    def test_failed_or_skipped_first_party_engine_is_never_qualified(self) -> None:
        for status in ("failed", "timedOut", "interrupted", "skipped"):
            with self.subTest(status=status):
                self.report(firefox_status=status)
                summary = self.summarize()
                self.assertEqual(summary["exit_code"], 1)
                self.assertTrue(summary["outcomes"]["chromium"]["application_tested"])
                self.assertFalse(summary["outcomes"]["firefox"]["application_tested"])

    def test_guacamole_failure_cannot_be_hidden_by_available_assets(self) -> None:
        for status in ("failed", "skipped"):
            self.report(guacamole_status=status)
            summary = self.summarize()
            self.assertEqual(summary["exit_code"], 1)
            self.assertEqual(summary["outcomes"]["firefox"]["guacamole"]["status"], status)

    def test_optional_missing_guacamole_coverage_is_explicitly_skipped(self) -> None:
        self.report(guacamole_status="skipped")
        summary = self.summarize(guacamole_available=False)
        self.assertEqual(summary["exit_code"], 0)
        self.assertEqual(summary["outcomes"]["firefox"]["guacamole"],
                         {"status": "skipped", "counts": {"skipped": 1}, "reason": "pinned assets missing"})

    def test_missing_browser_versions_and_runner_errors_prevent_success(self) -> None:
        self.report(versions=False)
        self.assertEqual(self.summarize()["exit_code"], 1)
        self.report()
        self.assertEqual(self.summarize(returncode=2)["exit_code"], 2)
        path = self.directory / "results.json"
        report = json.loads(path.read_text())
        report["errors"] = [{"message": "Worker crashed"}]
        path.write_text(json.dumps(report))
        self.assertEqual(self.summarize()["exit_code"], 1)

    def test_focused_results_never_claim_full_application_qualification(self) -> None:
        self.report()
        summary = run_browser_tests.summarize_results(self.directory, engines=["chromium", "firefox"],
            playwright_version=PLAYWRIGHT_VERSION, context="managed",
            returncode=0, guacamole_available=True, selection="panel")
        self.assertEqual(summary["exit_code"], 0)
        self.assertEqual(summary["scope"], "focused")
        self.assertTrue(all(outcome["selected_checks_passed"] for outcome in summary["outcomes"].values()))
        self.assertTrue(all(not outcome["application_tested"] for outcome in summary["outcomes"].values()))

    def test_focused_first_party_skips_are_failures_even_without_guacamole(self) -> None:
        self.report(firefox_status="skipped", guacamole_status="skipped")
        summary = run_browser_tests.summarize_results(self.directory, engines=["chromium", "firefox"],
            playwright_version=PLAYWRIGHT_VERSION, context="managed",
            returncode=0, guacamole_available=False, selection="panel")
        self.assertEqual(summary["exit_code"], 1)


class BrowserFixtureSafeguards(unittest.TestCase):
    def test_existing_files_or_linked_directories_are_rejected_before_openssl(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            private = root / "ca.key"
            private.write_text("unrelated private key")
            link = root / "link"
            link.symlink_to(root, target_is_directory=True)
            for candidate in (root, link):
                with patch.object(fixtures.subprocess, "run") as command:
                    with self.assertRaises(ValueError):
                        fixtures.create_certificates(candidate)
                    command.assert_not_called()
            self.assertEqual(private.read_text(), "unrelated private key")


class BrowserFaviconTests(unittest.TestCase):
    def serve(self, server):
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server

    def get(self, server, path, headers=None):
        connection = http.client.HTTPConnection(*server.server_address, timeout=5)
        self.addCleanup(connection.close)
        connection.request("GET", path, headers=headers or {})
        response = connection.getresponse()
        return response.status, dict(response.getheaders()), response.read().decode()

    def test_pairing_has_explicit_same_origin_svg_without_creating_nonce_for_icon(self) -> None:
        server = self.serve(ThreadingHTTPServer(("127.0.0.1", 0), PairingRequestHandler))
        state = server.pairing_state = PairingState({})
        status, headers, body = self.get(server, "/favicon.svg")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Type"], "image/svg+xml")
        self.assertIn("<svg", body)
        self.assertEqual(state._nonces, {})
        status, headers, body = self.get(server, "/devices")
        self.assertEqual(status, 200)
        self.assertIn('rel="icon" href="/favicon.svg"', body)
        self.assertIn("img-src 'self'", headers["Content-Security-Policy"])

    def test_approval_icon_remains_authenticated_and_does_not_contact_broker(self) -> None:
        password = "disposable browser test password"
        broker = Mock(return_value={"requests": []})
        server = self.serve(ApprovalServer(("127.0.0.1", 0), password_record("operator", password),
                                          "https://fixture.test", broker))
        headers = {"Host": "fixture.test"}
        self.assertEqual(self.get(server, "/favicon.svg", headers)[0], 401)
        headers["Authorization"] = "Basic " + base64.b64encode(f"operator:{password}".encode()).decode()
        status, response_headers, body = self.get(server, "/favicon.svg", headers)
        self.assertEqual(status, 200)
        self.assertEqual(response_headers["Content-Type"], "image/svg+xml")
        self.assertIn("img-src 'self'", response_headers["Content-Security-Policy"])
        self.assertIn("<svg", body)
        broker.assert_not_called()
        self.assertIn('rel="icon" href="/favicon.svg"', self.get(server, "/", headers)[2])


if __name__ == "__main__":
    unittest.main()

"""Check the actual request and callback evidence expected from a desktop browser."""

from __future__ import annotations

from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import sys
import unittest
from unittest.mock import Mock, patch
from urllib.request import urlopen

from desktop.blocking_check import run_check


@unittest.skipUnless(sys.platform.startswith("linux"), "Linux desktop browser check")
class BrowserFilterTests(unittest.TestCase):
    def probe(self, routes, *, flatpak=False):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        disk_scratch = directory / "var-tmp"
        disk_scratch.mkdir()
        parent = directory / ".var/app/org.mozilla.firefox/cache" if flatpak else disk_scratch
        threads = []
        profiles = []
        failures = []

        done = threading.Event()

        def browser(argv, **kwargs):
            self.assertTrue(kwargs["start_new_session"])
            profiles.append(Path(argv[argv.index("--profile") + 1]))
            def visit():
                try:
                    for route in ("", *routes):
                        with urlopen(argv[-1] + route, timeout=2) as response:
                            response.read()
                except Exception as exc:
                    failures.append(exc)
                finally:
                    done.set()
            threads.append(threading.Thread(target=visit))
            threads[-1].start()
            return Mock(pid=1234, poll=Mock(return_value=None))

        from http.server import ThreadingHTTPServer

        class _FastPollServer(ThreadingHTTPServer):
            def handle_request(self):
                # Wake promptly after the synthetic browser finishes its routes
                # instead of waiting out the 0.5s production poll interval.
                self.timeout = 0.01
                return super().handle_request()

        with (patch("desktop.blocking_check.os.geteuid", return_value=1000, create=True),
              patch("desktop.blocking_check.DEFAULT_SETUP_TMPDIR", disk_scratch),
              patch.object(Path, "home", return_value=directory),
              patch("desktop.blocking_check.shutil.which", return_value="/usr/bin/firefox-esr"),
              patch("desktop.blocking_check.subprocess.Popen", side_effect=browser),
              patch("desktop.blocking_check.ThreadingHTTPServer", _FastPollServer),
              patch("desktop.blocking_check.time", SimpleNamespace(monotonic=lambda: 10.0 if done.is_set() else 0.0)),
              patch("desktop.blocking_check.os.killpg", create=True)):
            result = run_check("firefox", flatpak=flatpak, timeout=2)
        for thread in threads:
            thread.join(3)
        self.assertFalse(failures)
        self.assertEqual(profiles[0].parent, parent)
        self.assertTrue(profiles[0].name.startswith("basaltwater-blocking-profile-"))
        self.assertFalse(profiles[0].exists())
        return result

    def test_retries_first_launch_and_correlates_the_control_with_the_block(self):
        result = self.probe(["control.js?1", "ads/custom_ads.js?1", "result/1/loaded/loaded",
                             "control.js?2", "result/2/loaded/blocked"])
        self.assertTrue(result["ok"])
        self.assertEqual(result["attempts"], 2)

    def test_browser_error_after_receiving_ad_cannot_report_protection(self):
        result = self.probe(["control.js?1", "ads/custom_ads.js?1", "result/1/loaded/blocked"])
        self.assertFalse(result["ok"])
        self.assertEqual(result["issue"], "ad_loaded")

    def test_flatpak_uses_its_accessible_cache_directory(self):
        result = self.probe(["control.js?1", "result/1/loaded/blocked"], flatpak=True)
        self.assertTrue(result["ok"])

    def test_callback_without_control_cannot_report_protection(self):
        result = self.probe(["result/1/loaded/blocked"])
        self.assertFalse(result["ok"])
        self.assertFalse(result["control_loaded"])

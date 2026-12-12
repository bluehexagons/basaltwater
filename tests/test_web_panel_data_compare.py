"""Comparison uses configured storage and serves only bounded, identified evidence."""

from __future__ import annotations

import http.client
import io
import os
from pathlib import Path
import socket
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from common.service_tools import data_compare, data_control, web_panel_data_compare as panel
from lib import data_client
from lib.data_actions import finding_revision
from sync.service_tools.scrub_findings import Findings, file_identity
from tests import test_web_panel_data_actions as data_tests


class ScrubComparisonTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.source, self.mirror, self.parity = (self.root / name for name in ("source", "mirror", "parity"))
        for path in (self.source, self.mirror, self.parity):
            path.mkdir()
        self.saved = {"scrub_specs": [[str(self.source), str(self.parity), "10%", "weekly"]],
                      "sync_specs": [[str(self.source), str(self.mirror), "daily"]]}
        self.enterContext(patch.object(data_compare, "load_setup_config", return_value=self.saved))
        operation_id = data_compare.get_sync_op_id(str(self.source), str(self.mirror))
        self.enterContext(patch.object(data_compare, "load_last_run", return_value={operation_id: 1700000000}))

    def finding(self, name, source, mirror, *, category="unrepairable"):
        self.file, self.copy = self.source / name, self.mirror / name
        if source is not None:
            self.file.write_bytes(source)
        self.copy.write_bytes(mirror)
        report = Findings(str(self.source), str(self.parity))
        report.record(name, {"category": category, "file_identity": file_identity(str(self.file))})
        return {"file": str(self.file), "directory": str(self.source), "database": str(self.parity),
                "finding": finding_revision(report.data["files"][name])}

    def test_svg_is_escaped_text_and_small_versions_are_compared(self):
        fields = self.finding("design.svg", b"<svg><script>danger()</script></svg>", b"<svg />")
        with data_compare.compare(fields) as (response, descriptors):
            self.assertEqual(descriptors, [])
            current, alternate = response["versions"]
            self.assertGreater(current["size"], alternate["size"])
            self.assertIn("size", response["observation"].lower())
            document = panel.render_comparison(fields, response, "csrf")
        self.assertIn(response["observation"], document)
        self.assertNotIn("<script>danger", document)
        self.assertIn("&lt;script&gt;danger()", document)
        self.assertIn("Review restoring this copy", document)
        self.assertIn("Last completed sync run", document)

    def test_stale_extra_or_unconfigured_parameters_never_open_files(self):
        fields = self.finding("file.txt", b"live", b"copy")
        with patch.object(data_compare, "_version") as open_version:
            for form in ({**fields, "finding": "0" * 64}, {**fields, "backup": str(self.copy)},
                         {**fields, "alternate": str(self.copy)},
                         {**fields, "database": str(self.mirror)}):
                with self.subTest(form=form), self.assertRaises(ValueError), data_compare.compare(form):
                    self.fail("Comparison should be rejected")
            open_version.assert_not_called()

    def test_only_distinct_configured_copies_are_selectable_and_selection_does_not_fall_back(self):
        fields = self.finding(".gitignore", b"live\n", b"mirror\n")
        backup = self.root / "backup"
        backup.mkdir()
        backup_copy = backup / self.file.name
        backup_copy.write_bytes(b"backup\n")
        self.saved["backup_specs"] = [[str(self.source), str(self.mirror), "daily"],
                                      [str(self.source), str(backup), "weekly"]]
        with data_compare.compare(fields) as (response, _):
            mirror, other = response["alternates"]
            self.assertEqual(response["selected_alternate"], mirror["key"])
            self.assertEqual(response["versions"][1]["text"], "mirror\n")
            self.assertEqual(other["path"], str(backup_copy))
        choice = {**fields, "alternate": other["key"]}
        with data_compare.compare(choice) as (response, _):
            self.assertEqual(response["selected_alternate"], other["key"])
            self.assertEqual(response["versions"][1]["text"], "backup\n")
        backup_copy.unlink()
        with data_compare.compare(choice) as (response, _):
            self.assertEqual(response["versions"][1]["path"], str(backup_copy))
            self.assertIn("file is missing", response["versions"][1]["note"])
        self.saved["backup_specs"].clear()
        with data_compare.compare(choice) as (response, _):
            self.assertIn("no longer available", response["versions"][1]["note"])
            self.assertNotIn("text", response["versions"][1])

    def test_short_sample_is_unavailable_instead_of_identical_or_truncated(self):
        fields = self.finding("opaque.bin", b"live", b"copy")
        with patch.object(data_compare.os, "pread", return_value=b""):
            with data_compare.compare(fields) as (response, _):
                self.assertFalse(response["observation"])
                for version in response["versions"]:
                    self.assertIn("did not return a readable sample", version["note"])
                    self.assertNotIn("can_restore", version)

    def test_copy_requires_usable_parity_and_current_review(self):
        for category in ("missing_parity", "invalid_parity", "unrepairable"):
            with self.subTest(category=category):
                fields = self.finding("file.txt", b"live", b"copy", category=category)
                if category == "unrepairable":
                    self.file.write_bytes(b"changed after finding")
                with data_compare.compare(fields) as (response, _):
                    self.assertEqual(response["versions"][1]["text"], "copy")
                    document = panel.render_comparison(fields, response, "csrf")
                self.assertNotIn("Review restoring this copy", document)
                self.assertIn("changed since the last check" if category == "unrepairable" else "requires usable parity", document)

    def test_reviewed_missing_file_can_be_restored(self):
        fields = self.finding("file.txt", None, b"copy", category="missing_file")
        with data_compare.compare(fields) as (response, _):
            self.assertTrue(response["versions"][1]["can_restore"])
            self.assertFalse(response["restore_notice"])

    def test_alias_of_current_inode_is_not_an_independent_copy(self):
        fields = self.finding("file.txt", b"live", b"copy")
        # Model a bind mount exposing the same singly linked inode at another path.
        open_regular = data_compare._open_regular
        with patch.object(data_compare, "_open_regular", side_effect=lambda path, stack:
                          open_regular(self.file if path == self.copy else path, stack)):
            with data_compare.compare(fields) as (response, _):
                self.assertIn("points to the current file", response["versions"][1]["note"])
                self.assertFalse(response["versions"][1].get("can_restore"))

    def test_symlinks_hardlinks_and_unavailable_mount_do_not_hide_other_version(self):
        fields = self.finding("file.txt", b"live", b"copy")
        external = self.root / "outside"
        external.write_text("private")
        self.copy.unlink()
        self.copy.symlink_to(external)
        with data_compare.compare(fields) as (response, _):
            self.assertEqual(response["versions"][0]["text"], "live")
            self.assertNotIn("text", response["versions"][1])
        self.copy.unlink()
        os.link(external, self.copy)
        with data_compare.compare(fields) as (response, _):
            self.assertNotIn("text", response["versions"][1])
        self.copy.unlink()
        self.copy.write_bytes(b"copy")

        def mounts(paths, *_):
            if str(self.source) in paths:
                raise ValueError("offline")

        with patch.object(data_compare, "require_scrub_mounts", side_effect=mounts):
            with data_compare.compare(fields) as (response, _):
                self.assertIn("mount is unavailable", response["versions"][0]["note"])
                self.assertEqual(response["versions"][1]["text"], "copy")

    def test_truncated_riff_and_media_range_use_real_local_transport(self):
        wave = b"RIFF" + (8).to_bytes(4, "little") + b"WAVEdata"
        fields = self.finding("clip.wav", b"RIFF" + (1000).to_bytes(4, "little") + b"WAVEdata", wave)
        socket_path = str(self.root / "test.sock")
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(socket_path)
            listener.listen(1)
            listener.settimeout(5)

            def listen():
                connection, _ = listener.accept()
                with connection:
                    data_control.handle(connection, os.getuid(), threading.BoundedSemaphore(2))

            worker = threading.Thread(target=listen, daemon=True)
            worker.start()
            previews = panel.PanelPreviews()
            with patch.object(data_client, "DATA_SOCKET", socket_path):
                result = previews.prepare(fields)
            worker.join(timeout=5)
            self.assertFalse(worker.is_alive())
        self.assertIn("appears truncated", result["versions"][0]["note"])
        self.assertNotIn("url", result["versions"][0])
        query = result["versions"][1]["url"].partition("?")[2]
        headers = http.client.HTTPMessage()
        headers["Range"] = "bytes=8-11"
        handler = SimpleNamespace(headers=headers, command="GET", send_response=Mock(), send_header=Mock(),
                                  end_headers=Mock(), wfile=io.BytesIO(), _send=Mock())
        try:
            panel.serve_media(handler, previews, query)
            handler.send_response.assert_called_once_with(206)
            handler.send_header.assert_any_call("Content-Range", "bytes 8-11/16")
            handler.send_header.assert_any_call("Content-Type", "audio/wav")
            self.assertEqual(handler.wfile.getvalue(), b"WAVE")
            self.copy.write_bytes(wave + b"changed")
            panel.serve_media(handler, previews, query)
            self.assertEqual(handler._send.call_args.args[0], 410)
            self.assertFalse(previews.media)
        finally:
            for media in previews.media.values():
                os.close(media.descriptor)


class CompareRouteTests(unittest.TestCase):
    setUp = data_tests.DataReviewTests.setUp
    handler = data_tests.DataReviewTests.handler

    def test_post_uses_csrf_and_rejects_arbitrary_alternate_paths(self):
        fields = {"directory": "/srv/data", "database": "/srv/parity", "file": "/srv/data/a.txt", "finding": "0" * 64}
        with patch.object(self.manager.previews, "prepare") as preview:
            for form, code in ((fields, 403), ({**fields, "csrf": "csrf", "backup": "/elsewhere"}, 400),
                               ({**fields, "csrf": "csrf", "alternate": "/elsewhere"}, 400),
                               ({**fields, "csrf": "csrf", "alternate": ["a" * 64, "b" * 64]}, 400)):
                handler = self.handler("/actions/data/compare", form)
                handler.do_POST()
                self.assertEqual(handler._send.call_args.args[0], code)
            preview.assert_not_called()

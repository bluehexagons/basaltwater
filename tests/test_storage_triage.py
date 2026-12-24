"""Durable reviewed batches and persistent disposition protections."""

from __future__ import annotations

from contextlib import nullcontext
from concurrent.futures import ThreadPoolExecutor
import copy
import errno
import hashlib
import json
import os
from pathlib import Path
import socket
import tempfile
from threading import BoundedSemaphore
import unittest
from unittest.mock import Mock, mock_open, patch

from common.service_tools import data_control, data_job
from common.service_tools.web_panel_data_actions import PanelData, confirmation_phrase
from lib import data_client
from lib.data_actions import finding_revision, validate_data_action
from lib.runtime_config import RuntimeConfig
from sync.service_tools import scrub_findings as findings, scrub_par2, storage_ops, sync_rsync


class TriageTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.source, self.database = self.root / "source", self.root / "parity"
        self.source.mkdir()
        self.database.mkdir()
        self.paths = [self.source / "one", self.source / "two"]
        for path in self.paths:
            path.write_bytes(b"damaged bytes")
            self.report().record(path.name, {"category": "unrepairable", "file_identity": findings.file_identity(str(path))})
        self.saved = {"scrub_specs": [[str(self.source), str(self.database), "10%", "weekly"]]}
        self.value = {"action": "quarantine", "directory": str(self.source), "database": str(self.database),
                      "job_id": "a" * 32, "items": [{"file": str(path), "finding": finding_revision(self.report().data["files"][path.name])} for path in self.paths]}
        self.state = self.root / "job.json"
        self.enterContext(patch.multiple(data_job, DATA_STATE=str(self.state), LOCK_FILE=str(self.root / "storage.lock")))
        self.enterContext(patch.object(data_job, "protected_path"))
        self.enterContext(patch.object(data_job, "_setup_owner", side_effect=lambda: nullcontext()))
        self.enterContext(patch.object(data_job, "can_manage_system_services", return_value=True))
        self.enterContext(patch.object(data_job, "load_setup_config", return_value=self.saved))
        self.mounts = self.enterContext(patch.object(findings, "_mount_points", return_value=frozenset()))
        original = os.fstat
        def owned(fd):
            info = original(fd)
            fields = list(info)
            fields[4] = 0
            return os.stat_result(fields, {"st_ctime_ns": info.st_ctime_ns})
        self.enterContext(patch.object(os, "fstat", side_effect=owned))
        self.enterContext(patch.object(os, "geteuid", return_value=0))

    def report(self):
        return findings.Findings(str(self.source), str(self.database))

    def result(self):
        return json.loads(self.state.read_text())

    def archive(self, job_id=None):
        return Path(data_job._payload_path(job_id or self.value["job_id"]) + ".claimed")

    def test_contract_exact_bounded_and_detached(self):
        validated = validate_data_action(self.value)
        validated["items"][0]["file"] = "changed"
        self.assertEqual(self.value["items"][0]["file"], str(self.paths[0]))
        for invalid in ({**self.value, "extra": 1}, {**self.value, "action": "accept"},
                        {**self.value, "items": []}, {**self.value, "items": self.value["items"] * 6},
                        {**self.value, "items": [self.value["items"][0]] * 2},
                        {**self.value, "items": [{**self.value["items"][0], "backup": ""}]}):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                validate_data_action(invalid)
        large = copy.deepcopy(self.value)
        large["items"] = [{"file": str(self.source / (str(i) + "x" * 950)), "finding": "a" * 64} for i in range(10)]
        with self.assertRaisesRegex(ValueError, "10000 bytes"):
            validate_data_action(large)

    def test_delete_skips_changed_file_and_processes_the_other_file(self):
        self.value["action"] = "delete"
        self.paths[1].write_bytes(b"replacement")
        self.assertEqual(data_job.run_action(self.value), 1)
        self.assertFalse(self.paths[0].exists())
        self.assertEqual(self.paths[1].read_bytes(), b"replacement")
        self.assertEqual([item["status"] for item in self.result()["items"]], ["completed", "skipped"])
        self.assertEqual([item["failure"] for item in data_job._record()["items"]], ["", "file_changed"])
        self.assertFalse(self.report().disposed("two"))

    def test_preflight_retains_distinct_failures_without_processing_files(self):
        def reject(path, *args):
            raise OSError(errno.EROFS if path == str(self.paths[0]) else errno.EACCES, "private evidence")
        with patch.object(data_job, "disposition_preflight", side_effect=reject), patch.object(data_job, "dispose") as dispose:
            self.assertEqual(data_job.run_action(self.value), 1)
            dispose.assert_not_called()
        self.assertEqual([item["failure"] for item in data_job._record()["items"]], ["read_only", "permission_denied"])
        self.assertNotIn("private evidence", self.state.read_text())

    def test_quarantine_rechecks_inconclusive_finding_even_when_identity_matches(self):
        report = self.report()
        report.record("one", {"category": "missing_parity", "file_identity": findings.file_identity(str(self.paths[0]))})
        self.value["items"][0]["finding"] = finding_revision(report.data["files"]["one"])
        identity = findings.file_identity(str(self.paths[0]))
        with patch.object(data_job, "examine", return_value={"category": "healthy", "file_identity": identity}) as examine:
            self.assertEqual(data_job.run_action(self.value), 0)
        examine.assert_called_once()
        self.assertTrue(self.paths[0].exists())
        self.assertFalse(self.report().active("one"))
        self.assertEqual(self.result()["items"][0]["category"], "healthy")

    def test_quarantine_resolves_rechecked_healthy_file_when_move_is_unavailable(self):
        self.paths[0].write_bytes(b"possibly replaced with a healthy file")
        identity = findings.file_identity(str(self.paths[0]))
        with patch.object(data_job, "examine", return_value={"category": "healthy", "file_identity": identity}), \
             patch.object(data_job, "disposition_preflight", side_effect=OSError(errno.EROFS, "read only")) as preflight:
            self.assertEqual(data_job.run_action(self.value), 1)
        preflight.assert_called_once_with(str(self.paths[1]), str(self.source), str(self.database), self.value["job_id"])
        self.assertEqual([item["failure"] for item in self.result()["items"]], ["", "read_only"])
        self.assertEqual(self.result()["items"][0]["category"], "healthy")
        self.assertFalse(self.report().active("one"))
        self.assertTrue(all(path.exists() for path in self.paths))

    def test_verify_batch_refreshes_changed_identity_before_quarantine(self):
        self.value["action"] = "verify"
        self.paths[1].write_bytes(b"replacement")
        def verify(path, directory, database, *, reviewed_identity):
            self.assertEqual(reviewed_identity, findings.file_identity(path))
            return {"category": "unrepairable", "file_identity": reviewed_identity}
        with patch.object(data_job, "examine", side_effect=verify) as examine:
            self.assertEqual(data_job.run_action(self.value), 1)
            self.assertEqual(examine.call_count, 2)
        self.assertEqual([item["status"] for item in self.result()["items"]], ["completed"] * 2)
        self.assertEqual(self.report().data["files"]["two"]["file_identity"], findings.file_identity(str(self.paths[1])))
        self.value.update(action="quarantine", job_id="b" * 32)
        for item, path in zip(self.value["items"], self.paths):
            item["finding"] = finding_revision(self.report().data["files"][path.name])
        self.assertEqual(data_job.run_action(self.value), 0)
        self.assertFalse(any(path.exists() for path in self.paths))

    def test_verify_batch_refreshes_legacy_missing_identity(self):
        report = self.report()
        del report.data["files"]["one"]["file_identity"]
        report.save()
        self.value.update(action="verify", items=[{"file": str(self.paths[0]),
                          "finding": finding_revision(report.data["files"]["one"])}])
        with patch.object(data_job, "examine", return_value={"category": "healthy"}) as examine:
            self.assertEqual(data_job.run_action(self.value), 0)
        self.assertEqual(examine.call_args.kwargs["reviewed_identity"], findings.file_identity(str(self.paths[0])))

    def test_quarantine_verifies_stale_file_and_uses_fresh_identity(self):
        self.paths[0].write_bytes(b"new damaged content")
        identity = findings.file_identity(str(self.paths[0]))
        with patch.object(data_job, "examine", return_value={"category": "unrepairable", "file_identity": identity}) as examine:
            self.assertEqual(data_job.run_action(self.value), 0)
        examine.assert_called_once_with(str(self.paths[0]), str(self.source), str(self.database), reviewed_identity=identity)
        self.assertEqual(Path(self.result()["items"][0]["destination"]).read_bytes(), b"new damaged content")
        self.assertEqual(self.report().data["dispositions"]["one"]["file_identity"], identity)

    def test_quarantine_healthy_or_inconclusive_file_stays_and_batch_continues(self):
        categories = ("healthy", "missing_parity", "invalid_parity", "io_error", "tool_error", "changed_during_scan", "missing_file")
        for index, category in enumerate(categories):
            with self.subTest(category=category):
                for path in self.paths:
                    path.write_bytes(b"damaged bytes")
                    self.report().record(path.name, {"category": "unrepairable", "file_identity": findings.file_identity(str(path))})
                self.value.update(job_id=f"{index:032x}", items=[
                    {"file": str(path), "finding": finding_revision(self.report().data["files"][path.name])}
                    for path in self.paths])
                self.paths[0].write_bytes(b"changed content")
                identity = findings.file_identity(str(self.paths[0]))
                with patch.object(data_job, "examine", return_value={"category": category, "file_identity": identity}):
                    self.assertEqual(data_job.run_action(self.value), 0 if category == "healthy" else 1)
                items = self.result()["items"]
                self.assertEqual(items[0]["category"], category)
                self.assertEqual(items[0]["status"], "completed" if category == "healthy" else "skipped")
                self.assertEqual(items[0]["destination"], "")
                self.assertTrue(self.paths[0].exists())
                self.assertFalse(self.paths[1].exists())
                self.assertEqual(items[1]["category"], "quarantine")
                self.assertEqual(self.report().active("one"), category != "healthy")

    def test_quarantine_legacy_identity_is_verified(self):
        report = self.report()
        del report.data["files"]["one"]["file_identity"]
        report.save()
        self.value["items"][0]["finding"] = finding_revision(report.data["files"]["one"])
        identity = findings.file_identity(str(self.paths[0]))
        with patch.object(data_job, "examine", return_value={"category": "repairable", "file_identity": identity}) as examine:
            self.assertEqual(data_job.run_action(self.value), 0)
        self.assertEqual(examine.call_count, 1)
        self.assertFalse(self.paths[0].exists())

    def test_quarantine_missing_file_is_skipped(self):
        self.paths[0].unlink()
        with patch.object(data_job, "examine", return_value={"category": "missing_file", "file_identity": None}):
            self.assertEqual(data_job.run_action(self.value), 1)
        self.assertEqual(self.result()["items"][0]["category"], "missing_file")
        self.assertEqual(self.result()["items"][0]["status"], "skipped")
        self.assertFalse(self.paths[1].exists())

    def test_quarantine_file_changing_during_verification_is_never_moved(self):
        self.paths[0].write_bytes(b"changed content")
        def race(path, directory, database, *, reviewed_identity):
            Path(path).write_bytes(b"changed again during verification")
            return {"category": "unrepairable", "file_identity": reviewed_identity}
        with patch.object(data_job, "examine", side_effect=race):
            self.assertEqual(data_job.run_action(self.value), 1)
        self.assertTrue(self.paths[0].exists())
        self.assertEqual(self.result()["items"][0]["category"], "changed_during_scan")
        self.assertNotIn("one", self.report().data["dispositions"])

    def test_quarantine_file_changing_after_verification_is_never_moved(self):
        self.paths[0].write_bytes(b"changed content")
        identity = findings.file_identity(str(self.paths[0]))
        dispose = data_job.dispose
        def race(path, *args):
            Path(path).write_bytes(b"changed again before move")
            return dispose(path, *args)
        self.value["items"] = self.value["items"][:1]
        with patch.object(data_job, "examine", return_value={"category": "repairable", "file_identity": identity}), \
             patch.object(data_job, "dispose", side_effect=race):
            self.assertEqual(data_job.run_action(self.value), 1)
        self.assertTrue(self.paths[0].exists())
        self.assertEqual(self.result()["items"][0]["status"], "skipped")
        self.assertEqual(self.result()["items"][0]["failure"], "file_changed")
        self.assertFalse(self.report().disposed("one"))

    def test_file_changed_after_intent_can_be_reviewed_again(self):
        self.value.update(action="delete", items=self.value["items"][:1])
        save = findings.Findings.save

        def change_after_intent(report):
            save(report)
            if report.disposed("one"):
                self.paths[0].write_bytes(b"changed after intent")

        with patch.object(findings.Findings, "save", change_after_intent):
            self.assertEqual(data_job.run_action(self.value), 1)
        self.assertEqual(self.result()["items"][0]["failure"], "file_changed")
        self.assertFalse(self.report().disposed("one"))
        self.assertEqual(self.paths[0].read_bytes(), b"changed after intent")
        report = self.report()
        report.record("one", {"category": "unrepairable", "file_identity": findings.file_identity(str(self.paths[0]))})
        self.value["items"][0]["finding"] = finding_revision(report.data["files"]["one"])
        self.value["job_id"] = "b" * 32
        self.assertEqual(data_job.run_action(self.value), 0)
        self.assertFalse(self.paths[0].exists())

    def test_changed_finding_blocks_only_that_quarantine_item(self):
        self.report().record("two", {"category": "repairable"})
        self.assertEqual(data_job.run_action(self.value), 1)
        self.assertFalse(self.paths[0].exists())
        self.assertTrue(self.paths[1].exists())
        self.assertEqual(self.result()["failure"], "finding_changed")

    def test_overlapping_scrubs_reject_disposition_for_protected_items(self):
        for index, directory in enumerate((self.source, self.root, self.source / "nested")):
            if index == 2:
                directory.mkdir()
                self.paths[1] = self.paths[1].rename(directory / "two")
                self.report().record("nested/two", {"category": "unrepairable", "file_identity": findings.file_identity(str(self.paths[1]))})
                self.value["items"][1] = {"file": str(self.paths[1]), "finding": finding_revision(self.report().data["files"]["nested/two"])}
            self.saved["scrub_specs"] = [self.saved["scrub_specs"][0],
                                          [str(directory), str(self.root / "other-parity"), "10%", "weekly"]]
            for action in ("quarantine", "delete"):
                with self.subTest(directory=directory, action=action):
                    self.value.update(action=action, job_id=f"{index * 2 + (action == 'delete'):032x}")
                    with patch.object(data_job, "dispose", return_value={"category": action}) as dispose:
                        self.assertEqual(data_job.run_action(self.value), 1)
                        if directory == self.source / "nested":
                            self.assertEqual([call.args[0] for call in dispose.call_args_list], [str(self.paths[0])])
                        else:
                            dispose.assert_not_called()
                    self.assertEqual(data_job._record()["failure"], "overlapping_scrubs")
                    self.assertEqual(self.result()["items"][1]["status"], "skipped")
                    self.assertTrue(all(path.exists() for path in self.paths))

    def test_overlapping_scrubs_still_allow_verification(self):
        self.saved["scrub_specs"].append([str(self.source), str(self.root / "other-parity"), "10%", "weekly"])
        self.value["action"] = "verify"
        with patch.object(data_job, "examine", return_value={"category": "healthy"}) as examine:
            self.assertEqual(data_job.run_action(self.value), 0)
        self.assertEqual(examine.call_count, 2)

    def test_disposition_cannot_remove_another_tasks_parity(self):
        self.saved["scrub_specs"].append([str(self.root / "other-source"), str(self.source), "10%", "weekly"])
        with patch.object(data_job, "dispose", return_value={"category": "quarantine"}) as dispose:
            self.assertEqual(data_job.run_action(self.value), 1)
            dispose.assert_not_called()
        self.assertEqual(data_job._record()["failure"], "reserved_path")
        self.assertTrue(all(path.exists() for path in self.paths))

    def test_disjoint_scrub_does_not_block_disposition(self):
        self.saved["scrub_specs"].append([str(self.root / "other-source"), str(self.root / "other-parity"), "10%", "weekly"])
        self.assertEqual(data_job.run_action(self.value), 0)

    def test_disposition_rejects_reserved_scrub_metadata(self):
        metadata = self.source / findings.METADATA_DIR
        metadata.mkdir()
        path = metadata / "manifest.json"
        path.write_bytes(b"metadata")
        with self.assertRaisesRegex(ValueError, "Reserved disposition path"):
            findings.disposition_preflight(str(path), str(self.source), str(self.database))
        self.assertEqual(path.read_bytes(), b"metadata")

    def test_per_item_race_preserves_partial_results(self):
        dispose = data_job.dispose
        def race(*args):
            result = dispose(*args)
            self.paths[1].write_bytes(b"new bytes after preflight")
            return result
        with patch.object(data_job, "dispose", side_effect=race):
            self.assertEqual(data_job.run_action(self.value), 1)
        self.assertEqual([item["status"] for item in self.result()["items"]], ["completed", "skipped"])
        self.assertTrue(self.paths[1].exists())

    def test_interruption_never_replays_and_reports_uncertainty(self):
        dispose = data_job.dispose
        def stop(*args):
            dispose(*args)
            raise KeyboardInterrupt()
        with patch.object(data_job, "dispose", side_effect=stop), self.assertRaises(KeyboardInterrupt):
            data_job.run_action(self.value)
        self.assertEqual([item["status"] for item in self.result()["items"]], ["unresolved", "skipped"])
        self.assertEqual(json.loads(self.archive().read_text()), self.result())
        with self.assertRaises(ValueError):
            data_job.run_action(self.value)
        # Even after another job occupies the latest slot, the durable claim remains.
        self.state.unlink()
        with self.assertRaises(FileExistsError):
            data_job.run_action(self.value)

    def test_batch_results_survive_another_job_in_the_latest_slot(self):
        self.assertEqual(data_job.run_action(self.value), 0)
        archived = self.archive()
        original = self.result()
        self.assertEqual(json.loads(archived.read_text()), original)
        self.assertEqual(archived.stat().st_mode & 0o777, 0o600)
        self.paths[0].write_bytes(b"replacement")
        self.report().record("one", {"category": "unrepairable", "file_identity": findings.file_identity(str(self.paths[0]))})
        self.value.update(action="verify", job_id="b" * 32,
                          items=[{"file": str(self.paths[0]), "finding": finding_revision(self.report().data["files"]["one"])}])
        with patch.object(data_job, "examine", return_value={"category": "healthy"}):
            self.assertEqual(data_job.run_action(self.value), 0)
        self.assertEqual(self.result()["parameters"]["job_id"], "b" * 32)
        self.assertEqual(json.loads(archived.read_text()), original)
        self.assertTrue(all(Path(item["destination"]).is_file() for item in original["items"]))

    def test_failed_initial_archive_write_prevents_effects_and_replay(self):
        write = data_job.write_json_atomic
        def fail_archive(path, *args, **kwargs):
            if str(path).endswith(".claimed"):
                raise OSError("evidence unavailable")
            return write(path, *args, **kwargs)
        with patch.object(data_job, "write_json_atomic", side_effect=fail_archive), patch.object(data_job, "dispose") as dispose:
            with self.assertRaises(OSError):
                data_job.run_action(self.value)
            dispose.assert_not_called()
        self.assertTrue(all(path.exists() for path in self.paths))
        self.assertFalse(self.state.exists())
        with self.assertRaises(FileExistsError):
            data_job.run_action(self.value)

    def test_archive_failure_after_move_stops_remaining_items(self):
        write = data_job.write_json_atomic
        failed = False
        def fail_once(path, value, **kwargs):
            nonlocal failed
            if str(path).endswith(".claimed") and value["items"][0]["status"] == "completed" and not failed:
                failed = True
                raise OSError("evidence write interrupted")
            return write(path, value, **kwargs)
        with patch.object(data_job, "write_json_atomic", side_effect=fail_once):
            self.assertEqual(data_job.run_action(self.value), 1)
        self.assertTrue(failed)
        self.assertFalse(self.paths[0].exists())
        self.assertTrue(self.paths[1].exists())
        self.assertEqual([item["status"] for item in self.result()["items"]], ["completed", "skipped"])
        self.assertEqual(json.loads(self.archive().read_text()), self.result())

    def test_quarantine_retains_relative_path_parity_and_excludes_inventory(self):
        self.source.chmod(0o2770)
        (self.database / "one.par2").write_bytes(b"parity evidence")
        self.assertEqual(data_job.run_action(self.value), 0)
        self.assertEqual([item["status"] for item in self.result()["items"]], ["completed"] * 2)
        self.assertFalse(any(path.exists() for path in self.paths))
        for item in self.result()["items"]:
            self.assertEqual(Path(item["destination"]).read_bytes(), b"damaged bytes")
            self.assertTrue(item["destination"].endswith(Path(item["file"]).name + ".corrupt"))
        self.assertEqual((self.source / findings.QUARANTINE_DIR).stat().st_mode & 0o7777, 0o700)
        self.assertTrue((self.database / "one.par2").exists())
        inventory = scrub_par2._scan_tree(str(self.source))
        self.assertFalse(any(files for _, _, files in inventory))
        scrub_par2._record_missing_files(str(self.source), str(self.database), set(), str(self.root / "log"))
        self.assertEqual(self.report().data["files"]["one"]["category"], "unrepairable")

    def test_quarantine_accepts_maximum_length_source_filename(self):
        name = "x" * os.pathconf(self.source, "PC_NAME_MAX")
        path = self.paths[0].rename(self.source / name)
        report = self.report()
        report.record(name, {"category": "unrepairable", "file_identity": findings.file_identity(str(path))})
        self.value["items"] = [{"file": str(path), "finding": finding_revision(report.data["files"][name])}]
        self.assertEqual(data_job.run_action(self.value), 0)
        destination = Path(self.report().data["dispositions"][name]["destination"])
        self.assertEqual(destination.name, "source.corrupt")
        self.assertEqual(destination.read_bytes(), b"damaged bytes")
        self.assertFalse(path.exists())

    def test_quarantine_stays_inside_nested_subvolume_and_mirrors_exclude_it(self):
        nested = self.source / "snapshots" / "sample"
        nested.mkdir(parents=True)
        path = nested / "one"
        self.paths[0].rename(path)
        self.report().record("snapshots/sample/one", {"category": "unrepairable", "file_identity": findings.file_identity(str(path))})
        self.value["items"] = [{"file": str(path), "finding": finding_revision(self.report().data["files"]["snapshots/sample/one"])}]
        real_stat = os.stat
        # Model a Btrfs subvolume's distinct device number, retaining real
        # temporary-directory rename/fsync/report behavior.
        def subvolume_stat(candidate, *args, **kwargs):
            info = real_stat(candidate, *args, **kwargs)
            if kwargs.get("dir_fd") is None and Path(candidate).is_relative_to(nested):
                fields = list(info)
                fields[2] = real_stat(self.source).st_dev + 1
                return os.stat_result(fields)
            return info
        with patch.object(findings.os, "stat", side_effect=subvolume_stat):
            self.assertEqual(findings.quarantine_root(str(path), str(self.source)), str(nested))
        with patch.object(findings, "quarantine_root", return_value=str(nested)):
            self.assertEqual(data_job.run_action(self.value), 0)
        destination = Path(self.result()["items"][0]["destination"])
        self.assertTrue(destination.is_relative_to(nested / findings.QUARANTINE_DIR))
        self.assertEqual(destination.read_bytes(), b"damaged bytes")
        inventory = scrub_par2._scan_tree(str(self.source))
        self.assertFalse(any(findings.QUARANTINE_DIR in root for root, _, _ in inventory))
        for conservative in (False, True):
            with sync_rsync._rsync_command(str(self.source), str(self.root / "mirror"), (), conservative) as (command, _):
                self.assertIn('--exclude=' + findings.QUARANTINE_DIR, command)

    def test_filesystem_failure_is_actionable_and_exception_text_stays_private(self):
        for index, (code, label) in enumerate(((errno.EROFS, "read_only"), (errno.EACCES, "permission_denied"),
                                              (errno.ENOSPC, "no_space"), (errno.EXDEV, "cross_device"))):
            self.value["job_id"] = f"{index:032x}"
            with patch.object(data_job, "disposition_preflight", side_effect=OSError(code, "PRIVATE host evidence")), \
                 patch.object(data_job, "dispose") as dispose:
                self.assertEqual(data_job.run_action(self.value), 1)
                dispose.assert_not_called()
            self.assertEqual(data_job._record()["failure"], label)
            self.assertTrue(all(item["failure"] == label for item in self.result()["items"]))
            self.assertNotIn("PRIVATE", self.state.read_text())

    def test_quarantine_stays_inside_same_device_bind_mount(self):
        nested = self.source / "bound data"
        nested.mkdir()
        path = self.paths[0].rename(nested / "one")
        self.report().record("bound data/one", {"category": "unrepairable", "file_identity": findings.file_identity(str(path))})
        self.value["items"] = [{"file": str(path), "finding": finding_revision(self.report().data["files"]["bound data/one"])}]
        self.saved["storage_mounts"] = [["data", str(nested)]]
        self.mounts.return_value = frozenset({str(nested)})
        self.assertEqual(path.stat().st_dev, self.source.stat().st_dev)
        self.assertFalse(os.path.ismount(nested))
        self.assertEqual(data_job.run_action(self.value), 0)
        destination = Path(self.result()["items"][0]["destination"])
        self.assertTrue(destination.is_relative_to(nested / findings.QUARANTINE_DIR))
        self.assertEqual(destination.read_bytes(), b"damaged bytes")
        self.assertFalse((self.source / findings.QUARANTINE_DIR).exists())

    def test_missing_mount_inventory_stops_before_disposition(self):
        self.mounts.side_effect = OSError("PRIVATE mount inventory unavailable")
        with patch.object(data_job, "dispose") as dispose:
            self.assertEqual(data_job.run_action(self.value), 1)
            dispose.assert_not_called()
        self.assertTrue(all(path.exists() for path in self.paths))
        self.assertNotIn("PRIVATE", self.state.read_text())

    def test_unmounted_declared_subtree_blocks_only_its_quarantine_item(self):
        nested = self.source / "nested"
        nested.mkdir()
        self.paths[1] = self.paths[1].rename(nested / "two")
        report = self.report()
        report.record("nested/two", {"category": "unrepairable", "file_identity": findings.file_identity(str(self.paths[1]))})
        self.value["items"][1] = {"file": str(self.paths[1]), "finding": finding_revision(report.data["files"]["nested/two"])}
        self.saved["storage_mounts"] = [["data", str(nested)]]
        with patch("lib.task_utils.os.path.ismount", return_value=False):
            self.assertEqual(data_job.run_action(self.value), 1)
        self.assertEqual([item["failure"] for item in self.result()["items"]], ["", "mount_unavailable"])
        self.assertFalse(self.paths[0].exists())
        self.assertTrue(self.paths[1].exists())

    def test_read_only_nested_mount_blocks_only_its_disposition_item(self):
        nested = self.source / "snapshot"
        nested.mkdir()
        self.paths[1] = self.paths[1].rename(nested / "two")
        report = self.report()
        report.record("snapshot/two", {"category": "unrepairable", "file_identity": findings.file_identity(str(self.paths[1]))})
        self.value["items"][1] = {"file": str(self.paths[1]), "finding": finding_revision(report.data["files"]["snapshot/two"])}
        self.mounts.return_value = frozenset({str(nested)})
        statvfs = os.statvfs

        def readonly(path):
            data = list(statvfs(path))
            if Path(path).is_relative_to(nested):
                data[8] |= os.ST_RDONLY
            return os.statvfs_result(data)

        with patch.object(findings.os, "statvfs", side_effect=readonly):
            self.assertEqual(data_job.run_action(self.value), 1)
        self.assertEqual([item["failure"] for item in self.result()["items"]], ["", "read_only"])
        self.assertFalse(self.paths[0].exists())
        self.assertTrue(self.paths[1].exists())
        self.assertFalse((nested / findings.QUARANTINE_DIR).exists())

    def test_disposition_initializes_empty_private_quarantine_left_by_old_worker(self):
        quarantine = self.source / findings.QUARANTINE_DIR
        quarantine.mkdir()
        quarantine.chmod(0o2700)
        self.value["action"] = "delete"
        with patch.object(findings, "stamp", return_value="2026-01-02T03:04:05+00:00"):
            self.report().record("one", {"category": "unrepairable", "file_identity": findings.file_identity(str(self.paths[0]))})
        self.assertEqual(data_job.run_action(self.value), 0)
        self.assertEqual(quarantine.stat().st_mode & 0o7777, 0o700)
        self.assertEqual((quarantine / ".owner").read_bytes(), b"basaltwater-quarantine-v1\n")
        self.assertFalse(any(path.exists() for path in self.paths))

    def test_nonempty_unmarked_quarantine_is_preserved(self):
        quarantine = self.source / findings.QUARANTINE_DIR
        quarantine.mkdir()
        quarantine.chmod(0o2700)
        previous_data = quarantine / "old.corrupt"
        previous_data.write_bytes(b"existing recovery data")
        self.assertEqual(data_job.run_action(self.value), 1)
        self.assertEqual(self.result()["failure"], "unsafe_quarantine")
        self.assertEqual(quarantine.stat().st_mode & 0o7777, 0o2700)
        self.assertEqual(list(quarantine.iterdir()), [previous_data])
        self.assertEqual(previous_data.read_bytes(), b"existing recovery data")
        self.assertTrue(all(path.exists() for path in self.paths))

    def test_recognized_quarantine_permissions_are_repaired_in_place(self):
        quarantine = self.source / findings.QUARANTINE_DIR
        quarantine.mkdir()
        quarantine.chmod(0o2775)
        marker = quarantine / ".owner"
        marker.write_bytes(b"basaltwater-quarantine-v1\n")
        marker.chmod(0o644)
        previous_data = quarantine / "old.corrupt"
        previous_data.write_bytes(b"existing recovery data")
        previous_mode = previous_data.stat().st_mode
        self.assertEqual(data_job.run_action(self.value), 0)
        self.assertEqual(quarantine.stat().st_mode & 0o7777, 0o700)
        self.assertEqual(marker.stat().st_mode & 0o7777, 0o600)
        self.assertEqual(previous_data.read_bytes(), b"existing recovery data")
        self.assertEqual(previous_data.stat().st_mode, previous_mode)
        self.assertFalse(any(path.exists() for path in self.paths))

    def test_quarantine_with_an_externally_writable_marker_is_rejected(self):
        quarantine = self.source / findings.QUARANTINE_DIR
        quarantine.mkdir()
        quarantine.chmod(0o775)
        marker = quarantine / ".owner"
        marker.write_bytes(b"basaltwater-quarantine-v1\n")
        marker.chmod(0o664)
        self.assertEqual(data_job.run_action(self.value), 1)
        self.assertEqual(self.result()["failure"], "unsafe_quarantine")
        self.assertEqual(quarantine.stat().st_mode & 0o777, 0o775)
        self.assertEqual(marker.stat().st_mode & 0o777, 0o664)
        self.assertTrue(all(path.exists() for path in self.paths))

    def test_worker_leaves_a_link_at_the_quarantine_path_untouched(self):
        quarantine = self.source / findings.QUARANTINE_DIR
        other = self.root / "other"
        other.mkdir(mode=0o755)
        quarantine.symlink_to(other, target_is_directory=True)
        self.assertEqual(data_job.run_action(self.value), 1)
        self.assertEqual(self.result()["failure"], "unsafe_quarantine")
        self.assertTrue(quarantine.is_symlink())
        self.assertFalse(list(other.iterdir()))
        self.assertTrue(all(path.exists() for path in self.paths))

    def test_delete_retains_parity_and_intent_on_ambiguous_failure(self):
        self.value["action"] = "delete"
        (self.database / "one.par2").write_bytes(b"parity")
        unlink = os.unlink
        def uncertain(path, *args, **kwargs):
            if str(path).endswith(".corrupt"):
                raise OSError("uncertain")
            return unlink(path, *args, **kwargs)
        with patch.object(findings.os, "unlink", side_effect=uncertain):
            self.assertEqual(data_job.run_action(self.value), 1)
        self.assertTrue(all(entry["state"] == "intent" for entry in self.report().data["dispositions"].values()))
        self.assertTrue((self.database / "one.par2").exists())
        self.assertEqual(self.result()["status"], "failed")
        self.assertTrue(all(item["status"] == "unresolved" for item in self.result()["items"]))

    def test_successful_delete_keeps_disposition(self):
        self.source.chmod(0o2770)
        self.value["action"] = "delete"
        self.assertEqual(data_job.run_action(self.value), 0)
        self.assertFalse(any(path.exists() for path in self.paths))
        self.assertTrue(all(entry["state"] == "completed" for entry in self.report().data["dispositions"].values()))

    def test_panel_dispatches_quarantine_and_delete_through_local_socket(self):
        def start(command, **kwargs):
            self.assertTrue(kwargs["check"])
            self.assertNotIn(str(self.source), " ".join(command))
            self.assertEqual(data_job.run_action(data_job.consume_data_job(command[-1])), 0)

        with socket.socket(socket.AF_UNIX) as listener, ThreadPoolExecutor() as executor:
            socket_path = str(self.root / "recovery.sock")
            listener.bind(socket_path)
            listener.listen()
            listener.settimeout(3)
            previews = BoundedSemaphore(2)

            def serve(count, uid):
                for _ in range(count):
                    connection, _ = listener.accept()
                    with connection:
                        data_control.handle(connection, uid, previews)

            with patch.object(data_client, "DATA_SOCKET", socket_path), \
                 patch.object(data_job, "_unit_state", return_value="inactive"), \
                 patch.object(data_control, "routine_unit_state", return_value="inactive"), \
                 patch.object(data_control, "protected_path"), \
                 patch.object(data_control.subprocess, "run", side_effect=start) as launch:
                refused = executor.submit(serve, 1, os.getuid() + 1)
                with self.assertRaises((OSError, ValueError)):
                    data_client.exchange({"action": "data-submit", "parameters": self.value})
                refused.result(timeout=3)
                launch.assert_not_called()

                panel = PanelData()
                for action, selected in zip(("quarantine", "delete"), self.value["items"]):
                    with self.subTest(action=action):
                        fields = {"action": action, "directory": str(self.source),
                                  "database": str(self.database), "items": [json.dumps(selected)]}
                        ticket, reviewed = panel.prepare(fields)
                        accepted = executor.submit(serve, 3, os.getuid())
                        panel.submit(ticket, confirmation_phrase(reviewed))
                        latest = panel.snapshot()["latest"]
                        accepted.result(timeout=3)
                        self.assertEqual(latest["parameters"], reviewed)
                        self.assertEqual(latest["status"], "succeeded")
                        self.assertEqual(latest["items"][0]["category"], action)
                        self.assertFalse(Path(selected["file"]).exists())
                        destination = Path(self.result()["items"][0]["destination"])
                        self.assertEqual(destination.exists(), action == "quarantine")
                        if action == "quarantine":
                            self.assertEqual(destination.read_bytes(), b"damaged bytes")

    def test_symlink_hardlink_and_unrecognized_quarantine_rejected_before_effects(self):
        for case in ("symlink", "hardlink", "directory", "collision"):
            with self.subTest(case=case):
                if case == "symlink":
                    self.paths[1].unlink()
                    self.paths[1].symlink_to(self.paths[0])
                elif case == "hardlink":
                    self.paths[1].unlink()
                    os.link(self.paths[0], self.paths[1])
                elif case == "directory":
                    self.paths[1].unlink()
                    self.paths[1].write_bytes(b"damaged bytes")
                    quarantine = self.source / findings.QUARANTINE_DIR
                    quarantine.mkdir(mode=0o700)
                    (quarantine / ".owner").write_bytes(b"unrecognized")
                else:
                    quarantine = self.source / findings.QUARANTINE_DIR
                    (quarantine / ".owner").write_bytes(b"basaltwater-quarantine-v1\n")
                    (quarantine / ".owner").chmod(0o600)
                    # Ownership mocked at descriptor checks, never host state.
                    key = "a" * 32 + "-" + hashlib.sha256(b"one").hexdigest()[:16]
                    (quarantine / key).mkdir()
                self.value["job_id"] = "a" * 32
                for index, path in enumerate(self.paths):
                    if case != "symlink":
                        self.report().record(path.name, {"category": "unrepairable", "file_identity": findings.file_identity(str(path))})
                        self.value["items"][index]["finding"] = finding_revision(self.report().data["files"][path.name])
                with patch.object(data_job, "dispose", return_value={"category": "quarantine"}) as dispose:
                    if self.state.exists():
                        self.state.unlink()
                    for claim in self.root.glob("*.claimed"):
                        claim.unlink()
                    self.assertEqual(data_job.run_action(self.value), 1)
                    expected = {"symlink": [str(self.paths[0])], "collision": [str(self.paths[1])]}
                    self.assertEqual([call.args[0] for call in dispose.call_args_list], expected.get(case, []))
                self.assertTrue(self.paths[0].exists())

    def test_reappearing_path_requires_verification_and_mirror_protection_survives_health(self):
        self.assertEqual(data_job.run_action(self.value), 0)
        self.paths[0].write_bytes(b"new appearance")
        report = self.report()
        report.record("one", {"category": "healthy"})
        with patch.object(scrub_par2.subprocess, "run") as run:
            self.assertTrue(scrub_par2.create_par2(str(self.paths[0]), str(self.source), str(self.database), 10, str(self.root / "log")))
            run.assert_not_called()
        self.assertEqual(self.report().data["files"]["one"]["category"], "changed_unverified")
        report = self.report()
        report.record("one", {"category": "healthy"})
        report.record("two", {"category": "healthy"})
        mirror = self.root / "mirror"
        mirror.mkdir()
        result = storage_ops.validate_sync_integrity(str(self.source), str(mirror), RuntimeConfig.from_dict(self.saved))
        self.assertIn("one", result.excluded_paths)
        self.assertIn("two", result.excluded_paths)
        self.assertIn(findings.QUARANTINE_DIR, result.excluded_paths)
        self.assertEqual(result.warning, "")

    def test_quarantine_directory_and_completed_dispositions_do_not_warn_as_unresolved(self):
        self.assertEqual(data_job.run_action(self.value), 0)
        mirror = self.root / "mirror"
        mirror.mkdir()
        config = RuntimeConfig.from_dict(self.saved)
        result = storage_ops.validate_sync_integrity(str(self.source), str(mirror), config)
        self.assertEqual(set(result.excluded_paths), {"one", "two", findings.QUARANTINE_DIR})
        self.assertEqual(result.warning, "")

        # Even if findings.json has no dispositions (only .basaltwater-quarantine on disk),
        # keep excluding the quarantine directory without warning.
        report = self.report()
        report.data["dispositions"] = {}
        report.data["files"] = {}
        report.save()
        quarantine_only = storage_ops.validate_sync_integrity(str(self.source), str(mirror), config)
        self.assertEqual(quarantine_only.excluded_paths, (findings.QUARANTINE_DIR,))
        self.assertEqual(quarantine_only.warning, "")

        # Open findings and incomplete disposition intents still warn, without listing quarantine.
        report.record("three", {"category": "unrepairable"})
        report.data["dispositions"] = {
            "four": {"action": "quarantine", "state": "intent", "job_id": "c" * 32},
        }
        report.save()
        with_open = storage_ops.validate_sync_integrity(str(self.source), str(mirror), config)
        self.assertEqual(set(with_open.excluded_paths), {"three", "four", findings.QUARANTINE_DIR})
        self.assertIn("Preserved 2 path(s) with unresolved integrity findings: four, three", with_open.warning)
        self.assertNotIn(findings.QUARANTINE_DIR, with_open.warning)

        # Unreadable findings still exclude quarantine and enable copy_new_only, without calling quarantine a finding.
        Path(report.path).write_text("corrupt")
        unreadable = storage_ops.validate_sync_integrity(str(self.source), str(mirror), config)
        self.assertTrue(unreadable.copy_new_only)
        self.assertIn(findings.QUARANTINE_DIR, unreadable.excluded_paths)
        self.assertIn("Cannot read complete integrity findings", unreadable.warning)
        self.assertNotIn("unresolved integrity findings", unreadable.warning)

    def test_inactive_worker_maps_running_to_unresolved_without_replay(self):
        self.value["action"] = "verify"
        with patch.object(data_job, "examine", return_value={"category": "healthy"}):
            self.assertEqual(data_job.run_action(self.value), 0)
        record = self.result()
        record["status"] = "running"
        record["items"][0]["status"] = "running"
        record["items"][1]["status"] = "pending"
        self.state.write_text(json.dumps(record))
        with patch.object(data_job, "_unit_state", return_value="inactive"), patch.object(data_job, "_setup_blocked", return_value=False):
            observed = data_job.job_status()["latest"]
        self.assertEqual([item["status"] for item in observed["items"]], ["unresolved", "skipped"])

    def test_fresh_verification_of_replacement_survives_daily_maintenance(self):
        self.assertEqual(data_job.run_action(self.value), 0)
        self.paths[0].write_bytes(b"verified replacement")
        healthy = {"category": "healthy", "file_identity": findings.file_identity(str(self.paths[0]))}
        with patch.object(scrub_par2, "examine", return_value=healthy):
            self.assertEqual(scrub_par2.verify_repair(str(self.paths[0]), str(self.source), str(self.database),
                                                    str(self.root / "log")), scrub_par2.VERIFY_OK)
        with patch.object(scrub_par2.subprocess, "run") as run:
            self.assertTrue(scrub_par2.create_par2(str(self.paths[0]), str(self.source), str(self.database),
                                                  10, str(self.root / "log")))
            self.assertFalse(self.report().active("one"))
            self.assertTrue(self.report().disposed("one"))
            self.paths[0].write_bytes(b"another unverified replacement")
            self.assertTrue(scrub_par2.create_par2(str(self.paths[0]), str(self.source), str(self.database),
                                                  10, str(self.root / "log")))
            self.assertTrue(self.report().active("one"))
            run.assert_not_called()

    def test_full_scan_does_not_reopen_absence_or_create_reinserted_baseline(self):
        self.assertEqual(data_job.run_action(self.value), 0)
        with patch.object(scrub_par2, "create_operation_logger", return_value=Mock()), patch.object(scrub_par2, "log"), patch.object(scrub_par2.subprocess, "run") as run:
            result = scrub_par2.scrub_directory(str(self.source), str(self.database), 10,
                                                str(self.root / "log"), verify=True, suppress_notifications=True)
            self.assertTrue(result["ok"])
            self.paths[0].write_bytes(b"unreviewed replacement")
            result = scrub_par2.scrub_directory(str(self.source), str(self.database), 10,
                                                str(self.root / "log"), verify=True, suppress_notifications=True)
            self.assertFalse(result["ok"])
            run.assert_not_called()
        self.assertEqual(self.report().data["files"]["one"]["category"], "missing_parity")
        self.assertTrue(self.report().disposed("one"))

    def test_rename_collision_after_intent_does_not_clobber(self):
        save = findings.Findings.save
        def collide(report):
            save(report)
            for entry in report.data.get("dispositions", {}).values():
                if entry["state"] == "intent":
                    Path(entry["destination"]).write_bytes(b"collision evidence")
        with patch.object(findings.Findings, "save", collide):
            self.assertEqual(data_job.run_action(self.value), 1)
        self.assertTrue(all(path.exists() for path in self.paths))
        self.assertTrue(all(item["status"] == "unresolved" for item in self.result()["items"]))
        for entry in self.report().data["dispositions"].values():
            self.assertEqual(Path(entry["destination"]).read_bytes(), b"collision evidence")

    def test_nested_path_is_retained_and_new_review_can_dispose_reappearance(self):
        nested = self.source / "nested"
        nested.mkdir()
        path = nested / "one"
        self.paths[0].rename(path)
        self.report().record("nested/one", {"category": "unrepairable", "file_identity": findings.file_identity(str(path))})
        self.value["items"] = [{"file": str(path), "finding": finding_revision(self.report().data["files"]["nested/one"])}]
        self.assertEqual(data_job.run_action(self.value), 0)
        self.assertTrue(self.result()["items"][0]["destination"].endswith("nested/one.corrupt"))
        path.write_bytes(b"different damaged content")
        self.report().record("nested/one", {"category": "unrepairable", "file_identity": findings.file_identity(str(path))})
        self.value["job_id"] = "b" * 32
        self.value["items"][0]["finding"] = finding_revision(self.report().data["files"]["nested/one"])
        self.assertEqual(data_job.run_action(self.value), 0)
        self.assertEqual(len(self.report().data["dispositions"]["nested/one"]["history"]), 1)


class QuarantineMountInventoryTests(unittest.TestCase):
    def test_kernel_escaped_mount_paths_are_decoded(self):
        table = ("20 1 0:7 / / rw - tmpfs none rw\n"
                 "21 20 0:7 /bound /srv/bound\\040data rw - tmpfs none rw\n"
                 "22 20 0:7 /bound /srv/bound\u00a0data\udcff rw - tmpfs none rw\n")
        with patch("builtins.open", mock_open(read_data=table)):
            self.assertEqual(findings._mount_points(), frozenset({"/", "/srv/bound data", "/srv/bound\u00a0data\udcff"}))

    def test_mount_fallback_ignores_dormant_automounts(self):
        table = ("20 1 0:7 / / rw - tmpfs none rw\n"
                 "21 20 0:8 / /srv/dormant rw - autofs systemd rw\n"
                 "22 20 0:9 / /srv/active rw - autofs systemd rw\n"
                 "23 22 0:10 / /srv/active rw - cifs //example/share rw\n")
        with patch("builtins.open", mock_open(read_data=table)):
            self.assertEqual(findings._mount_points(), frozenset({"/", "/srv/dormant", "/srv/active"}))
            self.assertEqual(findings._mount_points(include_automounts=False), frozenset({"/", "/srv/active"}))

    def test_empty_malformed_and_oversized_mount_tables_are_rejected(self):
        for table in ("", "invalid mount\n", "x" * (1024 * 1024 + 1)):
            with self.subTest(length=len(table)), patch("builtins.open", mock_open(read_data=table)), self.assertRaises(ValueError):
                findings._mount_points()

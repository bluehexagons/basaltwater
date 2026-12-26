"""Exercise agent-reviewed development evidence retention in temporary homes."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zipfile

from scripts import archive_development as archive


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.object(archive, "_mounts", return_value={"/": "ext4"}))
        self.busy = self.enterContext(patch.object(archive, "process_uses_path", return_value=False))
        self.disk = self.enterContext(patch.object(archive.shutil, "disk_usage", return_value=SimpleNamespace(free=10**11)))
        self.root = self.home / ".local/state/game-testing/evidence/QA-R001"
        self.root.mkdir(parents=True)
        self.plan = {"notes": "Exercise the new menu", "files": {}}
        for name, action in (("menu.png", "highlight"), ("report.md", "archive"), ("frame.png", "discard")):
            path = self.root / name
            path.write_bytes(name.encode())
            old = time.time() - archive.AGE - 60
            os.utime(path, (old, old))
            self.plan["files"][str(path.relative_to(self.home))] = action

    def preview(self):
        return archive.maintain(self.home, self.plan)["preview"]

    def test_preview_verified_apply_and_replay(self):
        token = self.preview()
        self.assertFalse((self.home / "Archives").exists())
        other = self.root / "other.png"
        other.touch()
        old = time.time() - archive.AGE - 60
        os.utime(other, (old, old))
        result = archive.maintain(self.home, self.plan, apply=token)
        path = Path(result["archive"])
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        with zipfile.ZipFile(path) as bundle:
            self.assertEqual(bundle.read("README.md").decode(), self.plan["notes"])
            self.assertEqual(len(json.loads(bundle.read("manifest.json"))), 3)
            for name, action in self.plan["files"].items():
                self.assertFalse((self.home / name).exists())
                if action != "discard":
                    self.assertEqual(bundle.read(action + "/" + name), Path(name).name.encode())
            self.assertFalse(any(n.endswith("frame.png") for n in bundle.namelist()))
        self.assertTrue(other.exists())
        with self.assertRaises(FileNotFoundError):
            archive.maintain(self.home, self.plan, apply=token)

    def test_corrupt_readback_and_no_space_leave_all_sources(self):
        token = self.preview()
        with patch.object(archive.zipfile.ZipFile, "read", return_value=b"{}"):
            with self.assertRaisesRegex(ValueError, "mismatch"):
                archive.maintain(self.home, self.plan, apply=token)
        self.disk.return_value.free = 0
        with self.assertRaisesRegex(ValueError, "space"):
            archive.maintain(self.home, self.plan, apply=token)
        self.assertEqual(len(list(self.root.iterdir())), 3)
        self.assertFalse(list(self.home.rglob("*.zip")))

    def test_reopens_large_discard_receipts_with_separate_index_limits(self):
        _, source, _ = self.routine_plan()
        result = archive.maintain(self.home, self.plan, apply=self.preview())
        with zipfile.ZipFile(result["archive"]) as bundle:
            manifest = bundle.getinfo("manifest.json")
            with patch.object(manifest, "file_size", 18 * 1024**2):
                self.assertEqual(archive._zip_index(bundle)[source]["action"], "discard")
            for member, limit in (("README.md", 16 * 1024**2), ("manifest.json", archive.MAX_MANIFEST_BYTES)):
                with self.subTest(member=member), patch.object(bundle.getinfo(member), "file_size", limit + 1):
                    with self.assertRaisesRegex(ValueError, "Oversized"):
                        archive._zip_index(bundle)

    def test_unreadable_receipt_stops_before_publication_and_cleanup(self):
        _, source, _ = self.routine_plan()
        token = self.preview()
        with patch.object(archive, "MAX_MANIFEST_BYTES", 32), self.assertRaisesRegex(ValueError, "Split"):
            archive.maintain(self.home, self.plan, apply=token)
        self.assertTrue((self.home / source).is_file())
        self.assertFalse(list(self.home.rglob("*.zip")))

    def test_plan_drift_and_active_or_recent_evidence(self):
        token = self.preview()
        self.plan["notes"] += " revised"
        with self.assertRaisesRegex(ValueError, "changed"):
            archive.maintain(self.home, self.plan, apply=token)
        self.busy.return_value = True
        with self.assertRaisesRegex(ValueError, "in use"):
            self.preview()
        self.busy.return_value = False
        (self.root / "frame.png").touch()
        with self.assertRaisesRegex(ValueError, "recent"):
            self.preview()

    def test_change_during_verification_stops_publication(self):
        token = self.preview()
        write = archive._write

        def replace(*args):
            write(*args)
            (self.root / "frame.png").write_bytes(b"replacement")

        with patch.object(archive, "_write", side_effect=replace), self.assertRaises(ValueError):
            archive.maintain(self.home, self.plan, apply=token)
        self.assertEqual(len(list(self.root.iterdir())), 3)
        self.assertFalse(list(self.home.rglob("*.zip")))

    def test_unlisted_recent_output_blocks_a_previously_idle_run(self):
        token = self.preview()
        nested = self.root / "other-seat"
        nested.mkdir()
        (nested / "live.json").touch()
        with self.assertRaisesRegex(ValueError, "Recent activity"):
            archive.maintain(self.home, self.plan, apply=token)
        self.assertTrue((self.root / "frame.png").exists())

    def test_desktop_sessions_are_independent_but_aliases_protect_originals(self):
        directory = self.home / "Pictures/basaltwater"
        directory.mkdir(parents=True)
        capture = directory / "desktop-1234567890123456789-1234abcd.png"
        (self.root / "menu.png").rename(capture)
        (directory / "recent.png").touch()
        self.plan["files"] = {str(capture.relative_to(self.home)): "highlight"}
        self.preview()
        (directory / "alias.png").symlink_to(capture.name)
        with self.assertRaisesRegex(ValueError, "link target"):
            self.preview()

    def test_replaced_archive_before_publication_leaves_sources(self):
        token = self.preview()
        inspect = archive._inspect

        def swap(*args):
            result = inspect(*args)
            for staged in self.home.glob("Archives/development/*/evidence.zip"):
                staged.unlink()
                staged.write_bytes(b"replacement")
            return result

        with patch.object(archive, "_inspect", side_effect=swap), self.assertRaisesRegex(ValueError, "archive changed"):
            archive.maintain(self.home, self.plan, apply=token)
        self.assertEqual(len(list(self.root.iterdir())), 3)
        self.assertFalse(list(self.home.rglob("*.zip")))

    def test_reject_links_and_unreviewed_batches(self):
        name = str((self.root / "menu.png").relative_to(self.home))
        self.plan["files"][name] = "archive"
        with self.assertRaisesRegex(ValueError, "highlight"):
            self.preview()
        self.plan["files"][name] = "highlight"
        (self.root / "menu.png").unlink()
        (self.root / "menu.png").symlink_to("frame.png")
        with self.assertRaisesRegex(ValueError, "linked"):
            self.preview()

    def test_scope_and_protected_names(self):
        group = "repos/example/local-artifacts/projects/2026-02-01-demo"
        self.assertEqual(archive._group(group + "/captures/a.png"), Path(group))
        self.assertEqual(archive._group("Pictures/basaltwater/desktop-1234567890123456789-1234abcd.png"),
                         Path("Pictures/basaltwater"))
        for name in ("../a.png", "/tmp/a.png", "Pictures/personal.png", group + "/src/a.png",
                     group + "/captures/../a.png", group + "/reports/handoff.md", group + "/tmp/a.py",
                     group + "/captures/.git/a.png", group + "/captures/findings/a.png"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                archive._group(name)

    def test_tracked_project_files_block_cleanup(self):
        name = "repos/example/local-artifacts/projects/2026-02-01-demo/captures/a.png"
        target = self.home / name
        target.parent.mkdir(parents=True)
        (self.root / "menu.png").rename(target)
        self.plan["files"] = {name: "highlight"}
        with patch.object(archive.subprocess, "run", return_value=SimpleNamespace(stdout=b"tracked", stderr=b"")):
            with self.assertRaisesRegex(ValueError, "untracked"):
                self.preview()

    def test_generated_texture_requires_exact_layout_and_size(self):
        group = "repos/example/local-artifacts/projects/2026-02-01-demo"
        cache = group + "/tmp/profile/cache/material-textures/256-2.rgba"
        frame = group + "/captures/menu.png"
        self.plan["files"] = {frame: "highlight", cache: "discard"}
        old = time.time() - archive.AGE - 60
        for name in (cache, frame):
            path = self.home / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"fixture")
            os.utime(path, (old, old))
        with self.assertRaisesRegex(ValueError, "texture"):
            self.preview()
        os.truncate(self.home / cache, 256 * 256 * 4 + 36)
        os.utime(self.home / cache, (old, old))
        with patch.object(archive.subprocess, "run", return_value=SimpleNamespace(stdout=b"", stderr=b"")):
            self.assertEqual(len(self.preview()), 64)
        with self.assertRaises(ValueError):
            archive._group(group + "/captures/256-2.rgba")

    def archive_project_highlight(self):
        group = "repos/example/local-artifacts/projects/2026-02-01-demo"
        highlight = group + "/captures/menu.png"
        discarded = group + "/captures/frame.png"
        (self.home / highlight).parent.mkdir(parents=True)
        (self.root / "menu.png").rename(self.home / highlight)
        (self.root / "frame.png").rename(self.home / discarded)
        self.enterContext(patch.object(archive.subprocess, "run",
                                      return_value=SimpleNamespace(stdout=b"", stderr=b"")))
        self.plan["files"] = {highlight: "highlight"}
        prior = Path(archive.maintain(self.home, self.plan, apply=self.preview())["archive"])
        self.plan["files"] = {discarded: "discard"}
        self.plan["prior_highlights"] = {highlight: prior.name}
        return prior, highlight, discarded

    def test_verified_prior_highlight_allows_discard_only_project(self):
        prior, highlight, source = self.archive_project_highlight()
        result = archive.maintain(self.home, self.plan, apply=self.preview())
        self.assertEqual(result["discard_files"], 1)
        self.assertEqual(result["discard_bytes"], len(b"frame.png"))
        self.assertFalse((self.home / source).exists())
        self.assertTrue(prior.is_file())
        with zipfile.ZipFile(result["archive"]) as bundle:
            self.assertEqual(set(bundle.namelist()), {"README.md", "manifest.json"})
            proof = json.loads(bundle.read("manifest.json"))[source]["prior_highlight"]
            self.assertEqual((proof["archive"], proof["path"]), (prior.name, highlight))

    def test_prior_highlight_cannot_authorize_another_group_or_retained_files(self):
        _, _, source = self.archive_project_highlight()
        self.plan["files"][source] = "archive"
        with self.assertRaisesRegex(ValueError, "highlight"):
            self.preview()
        self.plan["files"] = {str((self.root / "report.md").relative_to(self.home)): "archive"}
        with self.assertRaisesRegex(ValueError, "highlight"):
            self.preview()

    def test_prior_archive_drift_invalidates_preview(self):
        prior, _, source = self.archive_project_highlight()
        token = self.preview()
        replacement = prior.with_name("replacement.zip")
        replacement.write_bytes(prior.read_bytes())
        replacement.chmod(0o600)
        replacement.replace(prior)
        with self.assertRaisesRegex(ValueError, "changed"):
            archive.maintain(self.home, self.plan, apply=token)
        self.assertTrue((self.home / source).is_file())

    def test_prior_highlight_hash_and_privacy_are_checked(self):
        prior, highlight, source = self.archive_project_highlight()
        prior.chmod(0o644)
        with self.assertRaisesRegex(ValueError, "private"):
            self.preview()
        prior.chmod(0o600)
        with zipfile.ZipFile(prior) as bundle:
            notes = bundle.read("README.md")
            manifest = bundle.read("manifest.json")
        with zipfile.ZipFile(prior, "w") as bundle:
            bundle.writestr("README.md", notes)
            bundle.writestr("manifest.json", manifest)
            bundle.writestr("highlight/" + highlight, b"other!!!")
        with self.assertRaisesRegex(ValueError, "checksum"):
            self.preview()
        self.assertTrue((self.home / source).is_file())

    def test_prior_archive_change_during_cleanup_preserves_sources(self):
        prior, _, source = self.archive_project_highlight()
        token = self.preview()
        remove = archive.remove_checked_path

        def replace(*args, **kwargs):
            prior.chmod(0o400)
            return remove(*args, **kwargs)

        with patch.object(archive, "remove_checked_path", side_effect=replace):
            with self.assertRaisesRegex(ValueError, "Cleanup interrupted"):
                archive.maintain(self.home, self.plan, apply=token)
        self.assertTrue((self.home / source).is_file())

    def routine_plan(self):
        group = "repos/example/local-artifacts/projects/2026-02-01-demo"
        source = group + "/captures/frame.png"
        (self.home / source).parent.mkdir(parents=True)
        (self.root / "frame.png").rename(self.home / source)
        self.enterContext(patch.object(archive.subprocess, "run",
                                      return_value=SimpleNamespace(stdout=b"", stderr=b"")))
        review = {"producer": "menu capture script", "reason": "routine preview frames"}
        self.plan = {"notes": "Cleared stale routine outputs", "files": {source: "discard"},
                     "routine_captures": {group: review}}
        return group, source, review

    def test_routine_captures_can_clear_without_an_archive_highlight(self):
        _, source, review = self.routine_plan()
        preview = archive.maintain(self.home, self.plan)
        self.assertEqual(preview["discard_files"], 1)
        self.assertFalse((self.home / "Archives").exists())
        result = archive.maintain(self.home, self.plan, apply=preview["preview"])
        self.assertFalse((self.home / source).exists())
        with zipfile.ZipFile(result["archive"]) as bundle:
            self.assertEqual(set(bundle.namelist()), {"README.md", "manifest.json"})
            record = json.loads(bundle.read("manifest.json"))[source]
            self.assertEqual(record["routine_capture"], review)
            self.assertNotIn("sha256", record)

    def test_routine_capture_exception_rejects_undeclared_or_nonmedia_sources(self):
        group, source, review = self.routine_plan()
        with patch.dict(self.plan, routine_captures={group + "-other": review}):
            with self.assertRaisesRegex(ValueError, "must match"):
                self.preview()
        self.plan["files"][source] = "archive"
        with self.assertRaisesRegex(ValueError, "only dated project media"):
            self.preview()
        buffer = group + "/tmp/uploads-1.bin"
        (self.home / buffer).parent.mkdir()
        (self.home / source).rename(self.home / buffer)
        self.plan["files"] = {buffer: "discard"}
        with self.assertRaisesRegex(ValueError, "only dated project media"):
            self.preview()

    def test_routine_capture_plan_still_rejects_recent_or_active_projects(self):
        _, source, _ = self.routine_plan()
        self.busy.return_value = True
        with self.assertRaisesRegex(ValueError, "in use"):
            self.preview()
        self.busy.return_value = False
        (self.home / source).touch()
        with self.assertRaisesRegex(ValueError, "recent"):
            self.preview()

    def generated_plan(self, seconds):
        group, source, review = self.routine_plan()
        self.plan.pop("routine_captures")
        self.now = time.time()
        self.enterContext(patch.object(archive.time, "time", return_value=self.now))
        old = self.now - seconds
        os.utime(self.home / source, (old, old))
        self.plan["generated_retention"] = {group: {**review, "last_activity_at": self.timestamp(old)}}
        return group, source

    @staticmethod
    def timestamp(value):
        return datetime.fromtimestamp(value, timezone.utc).isoformat().replace("+00:00", "Z")

    def settled_plan(self, seconds):
        group, source = self.generated_plan(seconds)
        settled_at = self.timestamp(self.now - seconds)
        proof = {"thread_id": "thread-example", "run_id": "run-example", "evidence_item_id": "item-example",
                 "settled_at": settled_at}
        self.plan["generated_retention"][group]["settled_thread"] = proof
        checks = {proof["thread_id"]: {"checked_at": self.timestamp(self.now - 30), "settled": True,
                                     "settled_at": settled_at, "latest_run_id": proof["run_id"],
                                     "latest_run_status": "completed", "active_run_id": None, "pending_work": False}}
        return group, source, checks

    def test_generated_tier_is_opt_in_and_checks_whole_project(self):
        group, source = self.generated_plan(archive.GENERATED_AGE + 60)
        token = self.preview()
        (self.home / group / "active.log").touch()
        with self.assertRaisesRegex(ValueError, "Recent activity"):
            archive.maintain(self.home, self.plan, apply=token)
        (self.home / group / "active.log").unlink()
        review = self.plan.pop("generated_retention")
        with self.assertRaisesRegex(ValueError, "recent"):
            self.preview()
        self.plan["generated_retention"] = review
        result = archive.maintain(self.home, self.plan, apply=token)
        with zipfile.ZipFile(result["archive"]) as bundle:
            self.assertEqual(set(bundle.namelist()), {"README.md", "manifest.json"})
            self.assertEqual(json.loads(bundle.read("manifest.json"))[source]["generated_retention"], review[group])

    def test_generated_tier_rejects_newer_activity_and_retained_material(self):
        group, source = self.generated_plan(archive.GENERATED_AGE - 60)
        with self.assertRaisesRegex(ValueError, "Recent recorded"):
            self.preview()
        self.plan["generated_retention"][group]["last_activity_at"] = self.timestamp(self.now - archive.GENERATED_AGE - 60)
        with self.assertRaisesRegex(ValueError, "recent"):
            self.preview()
        self.plan["files"][source] = "highlight"
        with self.assertRaisesRegex(ValueError, "discard-only"):
            self.preview()

    def test_short_windows_only_cover_dated_project_output(self):
        group = str(self.root.relative_to(self.home))
        self.plan["files"] = {group + "/frame.png": "discard"}
        self.plan["generated_retention"] = {group: {"producer": "QA", "reason": "intermediate",
                                                  "last_activity_at": self.timestamp(time.time() - archive.AGE - 60)}}
        with self.assertRaisesRegex(ValueError, "dated project"):
            self.preview()

    def test_settled_tier_refreshes_observation_without_changing_preview(self):
        _, source, checks = self.settled_plan(archive.SETTLED_AGE + 60)
        preview = archive.maintain(self.home, self.plan, thread_checks=checks)
        checks["thread-example"]["checked_at"] = self.timestamp(self.now - 1)
        result = archive.maintain(self.home, self.plan, apply=preview["preview"], thread_checks=checks)
        self.assertFalse((self.home / source).exists())
        with zipfile.ZipFile(result["archive"]) as bundle:
            metadata = json.loads(bundle.read("manifest.json"))[source]["generated_retention"]
            self.assertEqual(metadata["settled_thread"]["evidence_item_id"], "item-example")

    def test_settled_tier_rejects_missing_stale_or_changed_thread_state(self):
        _, source, checks = self.settled_plan(archive.SETTLED_AGE + 60)
        token = archive.maintain(self.home, self.plan, thread_checks=checks)["preview"]
        with self.assertRaisesRegex(ValueError, "fresh matching"):
            archive.maintain(self.home, self.plan, apply=token)
        for key, value in (("checked_at", self.timestamp(self.now - archive.THREAD_CHECK_AGE - 1)),
                           ("settled", False), ("active_run_id", "run-new"), ("pending_work", True),
                           ("latest_run_status", "failed"), ("latest_run_id", "run-new")):
            with self.subTest(key=key), patch.dict(checks["thread-example"], {key: value}):
                with self.assertRaisesRegex(ValueError, "fresh matching"):
                    archive.maintain(self.home, self.plan, apply=token, thread_checks=checks)
        self.assertTrue((self.home / source).exists())
        self.assertFalse((self.home / "Archives").exists())

    def test_settled_tier_waits_from_later_of_settlement_and_project_activity(self):
        group, _, checks = self.settled_plan(archive.SETTLED_AGE + 60)
        newer = self.timestamp(self.now - archive.SETTLED_AGE + 60)
        review = self.plan["generated_retention"][group]
        with patch.dict(review, last_activity_at=newer):
            with self.assertRaisesRegex(ValueError, "Recent recorded"):
                archive.maintain(self.home, self.plan, thread_checks=checks)
        review["settled_thread"]["settled_at"] = checks["thread-example"]["settled_at"] = newer
        with self.assertRaisesRegex(ValueError, "Recent recorded"):
            archive.maintain(self.home, self.plan, thread_checks=checks)

    def test_alias_to_parent_directory_protects_selected_generated_files(self):
        group, _ = self.generated_plan(archive.GENERATED_AGE + 60)
        (self.home / group / "linked-captures").symlink_to("captures")
        with self.assertRaisesRegex(ValueError, "link target"):
            self.preview()

    def test_alias_from_another_selected_group_protects_output(self):
        group, source = self.generated_plan(archive.GENERATED_AGE + 60)
        ordinary = str((self.root / "menu.png").relative_to(self.home))
        self.plan["files"][ordinary] = "highlight"
        (self.root / "linked-capture").symlink_to(self.home / source)
        with self.assertRaisesRegex(ValueError, "link target"):
            self.preview()

    def test_new_activity_after_publication_preserves_generated_output(self):
        _, source = self.generated_plan(archive.GENERATED_AGE + 60)
        token = self.preview()
        self.busy.side_effect = [False, False, True]
        with self.assertRaisesRegex(ValueError, "still in use"):
            archive.maintain(self.home, self.plan, apply=token)
        self.assertTrue((self.home / source).exists())
        self.assertEqual(len(list(self.home.rglob("*.zip"))), 1)

    def test_new_sibling_after_publication_preserves_generated_output(self):
        group, source = self.generated_plan(archive.GENERATED_AGE + 60)
        token = self.preview()
        check = archive._check_group

        def add_sibling(*args, **kwargs):
            if list(self.home.rglob("*.zip")):
                (self.home / group / "new.log").touch()
            return check(*args, **kwargs)

        with patch.object(archive, "_check_group", side_effect=add_sibling):
            with self.assertRaisesRegex(ValueError, "Recent activity"):
                archive.maintain(self.home, self.plan, apply=token)
        self.assertTrue((self.home / source).exists())

    def test_short_retention_requires_private_plan_and_thread_checks(self):
        _, _, checks = self.settled_plan(archive.SETTLED_AGE + 60)
        for name, data, private in (("plan.json", self.plan, False), ("checks.json", checks, True)):
            path = self.home / name
            path.write_text(json.dumps(data))
            path.chmod(0o644)
            with self.assertRaisesRegex(ValueError, "account-private"):
                archive._read_input(path, private=private)
            path.chmod(0o600)
            self.assertEqual(archive._read_input(path, private=private), data)

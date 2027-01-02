"""Exercise bundle delivery and personal-file preservation across providers."""

from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from common.agent_steps import install_managed_agent_skills
from common.t3code_steps import _ensure_t3_agent_skill
from lib.agent import skill_bundles as bundles
from lib.t3code_readiness import _t3_agent_skills_ready
from lib.agent.skill_bundles import install_skill_bundle, remove_skill_bundle
from lib.config import SetupConfig


class AgentSkillBundleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.source = self.root / "source"
        self.source.mkdir()
        self.destination = self.root / "destination"
        self.uid, self.gid = os.getuid(), os.getgid()
        self.addCleanup(patch.stopall)
        patch("lib.agent.skill_bundles.os.chown").start()
        patch("lib.atomic_io.os.fchown").start()
        self.entrypoint = b"---\nmetadata:\n  managed-by: basaltwater\n---\nOriginal\n"
        (self.source / "SKILL.md").write_bytes(self.entrypoint)

    def resource(self, name: str, content: bytes, mode: int = 0o644) -> Path:
        path = self.source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        path.chmod(mode)
        return path

    def install(self) -> bool:
        return install_skill_bundle(self.source, self.destination, self.uid, self.gid)

    def interrupt_completion(self) -> None:
        write_inventory = bundles.write_json_atomic

        def interrupt(path, value, **kwargs):
            if value.get("complete"):
                raise OSError("Interrupted completion record")
            return write_inventory(path, value, **kwargs)

        with patch.object(bundles, "write_json_atomic", side_effect=interrupt):
            with self.assertRaisesRegex(OSError, "Interrupted completion record"):
                self.install()
        self.assertFalse(bundles.skill_resources_ready(self.destination, self.uid))

    def test_binary_nested_resources_executable_scripts_and_idempotence(self) -> None:
        self.resource("references/nested/update.md", b"Migration details\n")
        self.resource("scripts/check.sh", b"#!/bin/sh\nexit 0\n", 0o755)
        self.resource("assets/sample.bin", bytes(range(256)))
        self.resource("agents/openai.yaml", b"interface: {}\n")
        self.assertTrue(self.install())
        for path in self.source.rglob("*"):
            if path.is_file():
                installed = self.destination / path.relative_to(self.source)
                self.assertEqual(installed.read_bytes(), path.read_bytes())
                expected_mode = 0o755 if path.stat().st_mode & 0o111 else 0o644
                self.assertEqual(installed.stat().st_mode & 0o777, expected_mode)
        self.assertEqual((self.destination / ".basaltwater-files.json").stat().st_mode & 0o777, 0o600)
        self.assertFalse(self.install())

    def test_upgrade_adopts_old_managed_entrypoint_and_refreshes_resources(self) -> None:
        self.destination.mkdir()
        (self.destination / "SKILL.md").write_bytes(self.entrypoint)
        reference = self.resource("references/update.md", b"v1")
        self.assertTrue(self.install())
        reference.write_bytes(b"v2")
        self.assertTrue(self.install())
        self.assertEqual((self.destination / "references/update.md").read_bytes(), b"v2")
        self.assertFalse(self.install())

    def test_generated_python_caches_do_not_change_the_installed_bundle(self) -> None:
        self.resource("scripts/check.py", b"print('check')\n")
        cache = self.resource("scripts/__pycache__/check.cpython-314.pyc", b"compiled")
        self.resource("scripts/check.pyc", b"legacy compiled")
        self.resource("scripts/check.pyo", b"legacy optimized")
        self.assertTrue(self.install())
        self.assertEqual(sorted(path.name for path in (self.destination / "scripts").iterdir()), ["check.py"])
        inventory = json.loads((self.destination / ".basaltwater-files.json").read_text())
        self.assertEqual(set(inventory["files"]), {"scripts/check.py"})
        cache.write_bytes(b"recompiled")
        self.assertFalse(self.install())
        self.assertTrue(bundles.skill_resources_ready(self.destination, self.uid))

    def test_interrupted_new_bundle_can_be_retried_without_adopting_personal_files(self) -> None:
        self.resource("references/first.md", b"first")
        self.resource("references/second.md", b"second")
        write = bundles._write

        def interrupt(path, *args):
            if path.name == "second.md":
                raise OSError("Interrupted skill installation")
            return write(path, *args)

        with patch.object(bundles, "_write", side_effect=interrupt):
            with self.assertRaisesRegex(OSError, "Interrupted"):
                self.install()
        self.assertEqual((self.destination / "references/first.md").read_bytes(), b"first")
        self.assertFalse(bundles.skill_resources_ready(self.destination, self.uid))
        personal = self.destination / "references/personal.md"
        personal.write_bytes(b"personal")
        self.assertTrue(self.install())
        self.assertEqual((self.destination / "references/second.md").read_bytes(), b"second")
        self.assertEqual(personal.read_bytes(), b"personal")
        self.assertTrue(bundles.skill_resources_ready(self.destination, self.uid))
        self.assertFalse(self.install())

    def test_interrupted_upgrade_retains_old_digests_and_claims_new_resources(self) -> None:
        old = self.resource("references/old.md", b"old version")
        self.install()
        old.write_bytes(b"new version")
        self.resource("references/added.md", b"new reference")
        self.resource("references/last.md", b"last reference")
        write = bundles._write

        def interrupt(path, *args):
            if path.name == "last.md":
                raise OSError("Interrupted skill upgrade")
            return write(path, *args)

        with patch.object(bundles, "_write", side_effect=interrupt):
            with self.assertRaisesRegex(OSError, "Interrupted"):
                self.install()
        self.assertEqual((self.destination / "references/old.md").read_bytes(), b"old version")
        self.assertEqual((self.destination / "references/added.md").read_bytes(), b"new reference")
        self.assertTrue(self.install())
        self.assertEqual((self.destination / "references/old.md").read_bytes(), b"new version")
        self.assertEqual((self.destination / "references/last.md").read_bytes(), b"last reference")
        self.assertTrue(bundles.skill_resources_ready(self.destination, self.uid))
        self.assertFalse(self.install())

    def test_collision_preflight_preserves_old_entrypoint(self) -> None:
        self.install()
        (self.source / "SKILL.md").write_bytes(self.entrypoint + b"New guidance\n")
        self.resource("references/update.md", b"managed")
        personal = self.destination / "references/update.md"
        personal.parent.mkdir()
        personal.write_bytes(b"personal")
        with self.assertRaisesRegex(RuntimeError, "personal or modified"):
            self.install()
        self.assertEqual((self.destination / "SKILL.md").read_bytes(), self.entrypoint)
        self.assertEqual(personal.read_bytes(), b"personal")

    def test_interrupted_existing_reference_upgrade_is_not_ready_until_retry(self) -> None:
        reference = self.resource("references/update.md", b"old reference")
        self.install()
        updated_entrypoint = self.entrypoint + b"New guidance\n"
        (self.source / "SKILL.md").write_bytes(updated_entrypoint)
        reference.write_bytes(b"new reference")
        write = bundles._write

        def interrupt(path, *args):
            if path.name == "update.md":
                raise OSError("Interrupted reference update")
            return write(path, *args)

        with patch.object(bundles, "_write", side_effect=interrupt):
            with self.assertRaisesRegex(OSError, "Interrupted"):
                self.install()
        self.assertEqual((self.destination / "SKILL.md").read_bytes(), updated_entrypoint)
        self.assertEqual((self.destination / "references/update.md").read_bytes(), b"old reference")
        self.assertFalse(bundles.skill_resources_ready(self.destination, self.uid))
        self.assertTrue(self.install())
        self.assertEqual((self.destination / "references/update.md").read_bytes(), b"new reference")
        self.assertTrue(bundles.skill_resources_ready(self.destination, self.uid))
        self.assertFalse(self.install())

    def test_interruption_before_completion_record_is_retryable_without_resource_changes(self) -> None:
        self.install()
        (self.source / "SKILL.md").write_bytes(self.entrypoint + b"Updated guidance\n")
        self.interrupt_completion()
        self.assertEqual((self.destination / "SKILL.md").read_bytes(), (self.source / "SKILL.md").read_bytes())
        self.assertFalse(bundles.skill_resources_ready(self.destination, self.uid))
        self.assertTrue(self.install())
        self.assertTrue(bundles.skill_resources_ready(self.destination, self.uid))
        self.assertFalse(self.install())

    def test_legacy_interruption_after_file_updates_repairs_stale_inventory(self) -> None:
        reference = self.resource("references/update.md", b"old reference")
        self.install()
        inventory = self.destination / ".basaltwater-files.json"
        value = json.loads(inventory.read_text())
        value.pop("complete")
        inventory.write_text(json.dumps(value))
        reference.write_bytes(b"new reference")
        (self.destination / "references/update.md").write_bytes(b"new reference")
        self.assertFalse(bundles.skill_resources_ready(self.destination, self.uid))
        self.assertTrue(self.install())
        self.assertTrue(bundles.skill_resources_ready(self.destination, self.uid))
        self.assertFalse(self.install())

    def test_interrupted_upgrade_can_retry_a_newer_source_or_roll_back(self) -> None:
        reference = self.resource("references/update.md", b"A")
        for retry in (b"C", b"A"):
            with self.subTest(retry=retry):
                reference.write_bytes(b"A")
                self.install()
                reference.write_bytes(b"B")
                self.interrupt_completion()
                self.assertEqual((self.destination / "references/update.md").read_bytes(), b"B")
                reference.write_bytes(retry)
                self.assertTrue(self.install())
                self.assertEqual((self.destination / "references/update.md").read_bytes(), retry)
                self.assertTrue(bundles.skill_resources_ready(self.destination, self.uid))
                self.assertFalse(self.install())

    def test_repeated_interruption_retains_actual_and_next_resource_digests(self) -> None:
        reference = self.resource("references/update.md", b"A")
        second = self.resource("references/z-last.md", b"A")
        self.install()
        reference.write_bytes(b"B")
        second.write_bytes(b"B")
        self.interrupt_completion()
        reference.write_bytes(b"C")
        second.write_bytes(b"C")
        with patch.object(bundles, "_write", side_effect=OSError("Interrupted before C")):
            with self.assertRaisesRegex(OSError, "Interrupted before C"):
                self.install()
        reference.write_bytes(b"D")
        second.write_bytes(b"D")
        write = bundles._write

        def interrupt(path, *args):
            if path.name == "z-last.md":
                raise OSError("Interrupted during D")
            return write(path, *args)

        with patch.object(bundles, "_write", side_effect=interrupt):
            with self.assertRaisesRegex(OSError, "Interrupted during D"):
                self.install()
        self.assertEqual((self.destination / "references/update.md").read_bytes(), b"D")
        self.assertEqual((self.destination / "references/z-last.md").read_bytes(), b"B")
        self.assertFalse(bundles.skill_resources_ready(self.destination, self.uid))
        reference.write_bytes(b"E")
        second.write_bytes(b"E")
        self.assertTrue(self.install())
        self.assertEqual((self.destination / "references/update.md").read_bytes(), b"E")
        self.assertEqual((self.destination / "references/z-last.md").read_bytes(), b"E")
        self.assertFalse(self.install())

    def test_failed_pending_checkpoint_does_not_publish_resource_changes(self) -> None:
        reference = self.resource("references/update.md", b"A")
        self.install()
        inventory = self.destination / ".basaltwater-files.json"
        previous_inventory = inventory.read_bytes()
        reference.write_bytes(b"B")
        (self.source / "SKILL.md").write_bytes(self.entrypoint + b"B guidance\n")
        with patch.object(bundles, "write_json_atomic", side_effect=OSError("Checkpoint failed")):
            with self.assertRaisesRegex(OSError, "Checkpoint failed"):
                self.install()
        self.assertEqual((self.destination / "references/update.md").read_bytes(), b"A")
        self.assertEqual((self.destination / "SKILL.md").read_bytes(), self.entrypoint)
        self.assertEqual(inventory.read_bytes(), previous_inventory)

    def test_pending_resources_are_removed_when_deleted_or_bundle_retired(self) -> None:
        reference = self.resource("references/update.md", b"A")
        for retire in (False, True):
            with self.subTest(retire=retire):
                reference.write_bytes(b"A")
                self.install()
                reference.write_bytes(b"B")
                added = self.resource("references/added.md", b"new in B")
                edited = self.resource("references/edited.md", b"managed in B")
                self.interrupt_completion()
                (self.destination / "references/edited.md").write_bytes(b"personal edits")
                reference.unlink()
                added.unlink()
                edited.unlink()
                if retire:
                    self.assertTrue(remove_skill_bundle(self.destination, self.uid))
                    self.assertFalse((self.destination / "SKILL.md").exists())
                else:
                    self.assertTrue(self.install())
                    self.assertFalse(self.install())
                self.assertFalse((self.destination / "references/update.md").exists())
                self.assertFalse((self.destination / "references/added.md").exists())
                self.assertEqual((self.destination / "references/edited.md").read_bytes(), b"personal edits")
                (self.destination / "references/edited.md").unlink()

    def test_personal_edit_after_interruption_blocks_cross_version_retry(self) -> None:
        reference = self.resource("references/update.md", b"A")
        self.install()
        reference.write_bytes(b"B")
        self.interrupt_completion()
        installed = self.destination / "references/update.md"
        installed.write_bytes(b"personal edits")
        inventory = self.destination / ".basaltwater-files.json"
        previous_inventory = inventory.read_bytes()
        reference.write_bytes(b"C")
        (self.source / "SKILL.md").write_bytes(self.entrypoint + b"C guidance\n")
        with self.assertRaisesRegex(RuntimeError, "personal or modified"):
            self.install()
        self.assertEqual(installed.read_bytes(), b"personal edits")
        self.assertEqual((self.destination / "SKILL.md").read_bytes(), self.entrypoint)
        self.assertEqual(inventory.read_bytes(), previous_inventory)

    def test_invalid_pending_inventory_fails_closed(self) -> None:
        self.resource("references/update.md", b"managed")
        self.install()
        inventory = self.destination / ".basaltwater-files.json"
        original = json.loads(inventory.read_text())
        invalid = (None, [], {"../outside.md": "0" * 64},
                   {"references/update.md": "invalid"}, {"references/update.md": ["0" * 64]})
        for pending in invalid:
            with self.subTest(pending=pending):
                value = {**original, "complete": False, "pending": pending}
                inventory.write_text(json.dumps(value))
                before = inventory.read_bytes()
                with self.assertRaisesRegex(RuntimeError, "Invalid.*inventory"):
                    self.install()
                with self.assertRaisesRegex(RuntimeError, "Invalid.*inventory"):
                    remove_skill_bundle(self.destination, self.uid)
                self.assertFalse(bundles.skill_resources_ready(self.destination, self.uid))
                self.assertEqual(inventory.read_bytes(), before)
                self.assertEqual((self.destination / "references/update.md").read_bytes(), b"managed")
        for complete in (True, None):
            with self.subTest(complete=complete):
                value = {**original, "pending": original["files"]}
                if complete is None:
                    value.pop("complete")
                inventory.write_text(json.dumps(value))
                with self.assertRaisesRegex(RuntimeError, "Invalid.*inventory"):
                    self.install()
                self.assertFalse(bundles.skill_resources_ready(self.destination, self.uid))

    def test_modified_tracked_resource_is_not_overwritten(self) -> None:
        self.resource("references/update.md", b"managed")
        self.install()
        personal = self.destination / "references/update.md"
        personal.write_bytes(b"personal edits")
        with self.assertRaisesRegex(RuntimeError, "personal or modified"):
            self.install()
        self.assertEqual(personal.read_bytes(), b"personal edits")

    def test_writable_inventory_cannot_hide_missing_resources(self) -> None:
        self.resource("references/update.md", b"managed")
        self.install()
        inventory = self.destination / ".basaltwater-files.json"
        inventory.chmod(0o666)
        self.assertFalse(bundles.skill_resources_ready(self.destination, self.uid))
        with self.assertRaisesRegex(RuntimeError, "inventory"):
            self.install()
        with self.assertRaisesRegex(RuntimeError, "inventory"):
            remove_skill_bundle(self.destination, self.uid)
        self.assertTrue((self.destination / "SKILL.md").exists())
        self.assertEqual((self.destination / "references/update.md").read_bytes(), b"managed")

    def test_inventory_version_requires_an_integer(self) -> None:
        self.install()
        inventory = self.destination / ".basaltwater-files.json"
        for version in (True, 1.0):
            with self.subTest(version=version):
                inventory.write_text(json.dumps({"version": version, "files": {}}))
                with self.assertRaisesRegex(RuntimeError, "inventory"):
                    self.install()
                self.assertFalse(bundles.skill_resources_ready(self.destination, self.uid))

    def test_stale_resources_removed_but_edits_and_personal_files_preserved(self) -> None:
        obsolete = self.resource("references/old/update.md", b"old")
        edited = self.resource("references/edited.md", b"original")
        self.install()
        personal = self.destination / "references/personal.md"
        personal.write_bytes(b"personal")
        retained = self.destination / "references/edited.md"
        retained.write_bytes(b"edits")
        obsolete.unlink()
        edited.unlink()
        self.assertTrue(self.install())
        self.assertFalse((self.destination / "references/old").exists())
        self.assertEqual(retained.read_bytes(), b"edits")
        self.assertEqual(personal.read_bytes(), b"personal")
        self.assertFalse(self.install())

    def test_retirement_removes_only_unchanged_managed_files(self) -> None:
        self.resource("references/update.md", b"managed")
        self.install()
        personal = self.destination / "notes.md"
        personal.write_bytes(b"personal")
        self.assertTrue(remove_skill_bundle(self.destination, self.uid))
        self.assertEqual(personal.read_bytes(), b"personal")
        self.assertFalse((self.destination / "SKILL.md").exists())
        self.assertFalse((self.destination / "references").exists())
        self.assertFalse((self.destination / ".basaltwater-files.json").exists())
        self.assertFalse(remove_skill_bundle(self.destination, self.uid))

    def test_unmanaged_entrypoint_retirement_does_not_touch_resources(self) -> None:
        self.resource("references/update.md", b"managed")
        self.install()
        (self.destination / "SKILL.md").write_bytes(b"Personal skill\n")
        self.assertFalse(remove_skill_bundle(self.destination, self.uid))
        self.assertEqual((self.destination / "references/update.md").read_bytes(), b"managed")

    def test_mentions_of_a_managed_marker_do_not_authorize_refresh_or_removal(self) -> None:
        self.resource("references/update.md", b"managed")
        self.install()
        entrypoint = self.destination / "SKILL.md"
        example = b"Example\n```yaml\nmetadata:\n  managed-by: basaltwater\n```\n\n---\nMore notes\n"
        for personal in (
            b"---\nname: personal\n---\n" + example,
            b"---\n---\n" + example,
            b"---\nname: personal\n---  \n" + example,
            b"---\nname: personal\n...\n" + example,
            b"---\nname: personal\n" + example,
            b"---\nmetadata:\n  managed-by: basaltwater-local\n---\n",
            b"---\ndescription: 'managed-by: basaltwater'\n---\n",
            b"Personal skill\nmanaged-by: basaltwater\n",
        ):
            with self.subTest(personal=personal):
                entrypoint.write_bytes(personal)
                self.assertFalse(bundles.skill_resources_ready(self.destination, self.uid))
                with self.assertRaisesRegex(RuntimeError, "unmanaged agent skill"):
                    self.install()
                self.assertFalse(remove_skill_bundle(self.destination, self.uid))
                self.assertEqual(entrypoint.read_bytes(), personal)
                self.assertEqual((self.destination / "references/update.md").read_bytes(), b"managed")

    def test_closing_delimiter_at_end_of_file_and_crlf_remain_recognizable(self) -> None:
        for ending in (b"---", b"---   \n", b"---\nBody\n"):
            with self.subTest(ending=ending):
                content = b"---\nmetadata:\n  managed-by: basaltwater\n" + ending
                self.assertTrue(bundles.managed_entrypoint(content.replace(b"\n", b"\r\n")))

    def test_retirement_preserves_modified_resources(self) -> None:
        self.resource("references/update.md", b"managed")
        self.install()
        reference = self.destination / "references/update.md"
        reference.write_bytes(b"personal edits")
        self.assertTrue(remove_skill_bundle(self.destination, self.uid))
        self.assertEqual(reference.read_bytes(), b"personal edits")

    def test_source_symlink_and_special_file_are_rejected(self) -> None:
        source = self.resource("assets/link", b"original")
        source.unlink()
        source.symlink_to(self.source / "SKILL.md")
        with self.assertRaisesRegex(RuntimeError, "symlinked"):
            self.install()
        source.unlink()
        os.mkfifo(source)
        with self.assertRaisesRegex(RuntimeError, "unsafe"):
            self.install()
        self.assertFalse(self.destination.exists())

    def test_destination_symlink_ancestor_cannot_write_outside_catalog(self) -> None:
        self.resource("references/update.md", b"managed")
        self.destination.mkdir()
        outside = self.root / "outside"
        outside.mkdir()
        (self.destination / "references").symlink_to(outside)
        with self.assertRaisesRegex(RuntimeError, "unsafe"):
            self.install()
        self.assertEqual(list(outside.iterdir()), [])
        self.assertFalse((self.destination / "SKILL.md").exists())

    def test_invalid_inventory_cannot_delete_unrelated_files(self) -> None:
        self.install()
        outside = self.root / "outside.md"
        outside.write_bytes(b"private")
        (self.destination / ".basaltwater-files.json").write_text(json.dumps({
            "version": 1, "files": {"../outside.md": "0" * 64},
        }))
        with self.assertRaisesRegex(RuntimeError, "Invalid.*inventory"):
            remove_skill_bundle(self.destination, self.uid)
        self.assertEqual(outside.read_bytes(), b"private")
        self.assertTrue((self.destination / "SKILL.md").exists())

    def test_symlinked_stale_resource_is_rejected_before_refresh(self) -> None:
        reference = self.resource("references/update.md", b"managed")
        self.install()
        reference.unlink()
        installed = self.destination / "references/update.md"
        installed.unlink()
        outside = self.root / "outside.md"
        outside.write_bytes(b"private")
        installed.symlink_to(outside)
        with self.assertRaisesRegex(RuntimeError, "unsafe"):
            self.install()
        self.assertEqual(outside.read_bytes(), b"private")

    def test_wrong_owner_is_rejected(self) -> None:
        self.install()
        with self.assertRaisesRegex(RuntimeError, "another user"):
            install_skill_bundle(self.source, self.destination, self.uid + 1, self.gid)

    def test_selected_provider_catalogs_and_claude_t3_readiness(self) -> None:
        home = self.root / "home"
        home.mkdir()
        account = SimpleNamespace(pw_dir=str(home), pw_uid=self.uid, pw_gid=self.gid)
        with patch("common.agent_steps.pwd.getpwnam", return_value=account):
            config = SetupConfig(host="vm", username="agent", system_type="agent_vm",
                                 agent_tools=["claude"], web_interfaces=["t3code"])
            self.assertTrue(_ensure_t3_agent_skill(config))
            self.assertFalse((home / ".agents").exists())
            self.assertTrue(_t3_agent_skills_ready(str(home), (".claude",)))
            reference = home / ".claude/skills/basaltwater-t3code/references/updates.md"
            self.assertTrue(reference.is_file())
            self.assertFalse(_ensure_t3_agent_skill(config))
            reference.unlink()
            self.assertFalse(_t3_agent_skills_ready(str(home), (".claude",)))
            self.assertTrue(_ensure_t3_agent_skill(config))
            config.install_codex = True
            self.assertTrue(_ensure_t3_agent_skill(config))
            self.assertTrue(_t3_agent_skills_ready(str(home), (".agents", ".claude")))
            (home / ".claude/skills/basaltwater-t3code/SKILL.md").unlink()
            self.assertFalse(_t3_agent_skills_ready(str(home), (".agents", ".claude")))

    def test_reconciliation_runs_in_each_selected_provider_catalog(self) -> None:
        home = self.root / "home"
        home.mkdir()
        source_root = self.root / "catalog"
        source_root.mkdir()
        self.source.rename(source_root / "example")
        account = SimpleNamespace(pw_dir=str(home), pw_uid=self.uid, pw_gid=self.gid)
        with patch("common.agent_steps.pwd.getpwnam", return_value=account):
            self.assertTrue(install_managed_agent_skills(
                "agent", ["codex", "opencode", "claude"], ("example",), source_root=str(source_root),
            ))
            self.assertTrue(install_managed_agent_skills(
                "agent", ["codex", "claude"], (), source_root=str(source_root), reconcile_skill_names=("example",),
            ))
        for catalog in (".agents", ".claude"):
            self.assertFalse((home / catalog / "skills/example").exists())

    def test_multi_catalog_install_reads_each_source_bundle_once(self) -> None:
        home = self.root / "home"
        home.mkdir()
        source_root = self.root / "catalog"
        source_root.mkdir()
        self.source.rename(source_root / "example")
        account = SimpleNamespace(pw_dir=str(home), pw_uid=self.uid, pw_gid=self.gid)
        with (
            patch("common.agent_steps.pwd.getpwnam", return_value=account),
            patch("common.agent_steps._source_bundle", wraps=bundles._source_bundle) as load_source,
            patch("lib.agent.skill_bundles._source_bundle", wraps=bundles._source_bundle) as bundle_load,
        ):
            self.assertTrue(install_managed_agent_skills(
                "agent", ["codex", "claude", "antigravity"], ("example",), source_root=str(source_root),
            ))
        self.assertEqual(load_source.call_count, 1)
        bundle_load.assert_not_called()
        for catalog in (".agents", ".claude", ".gemini/config"):
            self.assertTrue((home / catalog / "skills/example/SKILL.md").is_file())


if __name__ == "__main__":
    unittest.main()

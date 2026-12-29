"""Project-declared generated-output cleanup stays narrowly scoped."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from io import StringIO
import json
from unittest.mock import patch

from lib.agent import generated_cleanup as clean_generated
from lib.agent import storage_inventory as agent_storage_inventory


class GeneratedOutputCleanupScriptTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "repo"
        (self.root / "scripts").mkdir(parents=True)
        self.targets = [self.root / name for name in ("build", "dist", "htmlcov")]
        for target in self.targets:
            target.mkdir()
            (target / "output.bin").write_bytes(b"generated")
        (self.root / "artifacts").mkdir()
        (self.root / "artifacts" / "screenshot.png").write_bytes(b"keep")
        (self.root / ".venv").mkdir()
        (self.root / ".venv" / "state").write_text("keep")
        (self.root / ".git").mkdir()
        (self.root / ".git" / "HEAD").write_text("keep")
        (self.root / "src").mkdir()
        (self.root / "src" / "module.py").write_text("keep")
        (self.root / "docs" / "brand").mkdir(parents=True)
        (self.root / "docs" / "brand" / "logo.svg").write_text("keep")
        (self.root / ".basaltwater").mkdir()
        self.policy = {"version": 1, "instructions": "Preserve evidence.", "preserve": ["artifacts"],
                       "rules": [{"name": "build", "strategy": "generated", "instructions": "Rebuildable output.",
                                  "paths": ["build", "dist", "htmlcov"]}]}
        self.write_policy()
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.object(agent_storage_inventory, "_mounts", return_value={"/": "ext4"}))
        self.git = self.stack.enter_context(patch.object(
            clean_generated.subprocess, "run",
            return_value=subprocess.CompletedProcess([], 1),
        ))
        self.inventory = self.stack.enter_context(patch.object(
            clean_generated.agent_storage_inventory, "inspect_storage", side_effect=self.scan,
        ))
        self.process_use = self.stack.enter_context(patch.object(
            clean_generated.cleanup_paths, "process_uses_path", return_value=False,
        ))

    def write_policy(self):
        (self.root / ".basaltwater/cleanup.json").write_text(json.dumps(self.policy))

    def run_cleanup(self, *, apply=False, rule="build"):
        return clean_generated.clean_generated(str(self.root), rule, apply=apply)

    def scan(self, *, home, paths, max_entries, timeout):
        self.assertEqual(home, str(self.root))
        self.assertEqual(paths, [str(path) for path in self.targets])
        self.assertLessEqual(max_entries, 50_000)
        self.assertLessEqual(timeout, 10)
        rows = []
        for raw_path in paths:
            path = Path(raw_path)
            if not path.exists():
                rows.append({"path": raw_path, "status": "absent", "allocated_bytes": 0,
                             "owner_uid": None, "other_owner_entries": 0, "issues": []})
                continue
            allocated = sum(entry.stat().st_size for entry in path.rglob("*"))
            rows.append({"path": raw_path, "status": "measured", "allocated_bytes": allocated,
                         "owner_uid": os.getuid(), "other_owner_entries": 0, "issues": []})
        return {"issues": [], "candidates": rows}

    def test_preview_lists_targets_without_deleting(self):
        output = StringIO()
        with redirect_stdout(output):
            self.assertEqual(self.run_cleanup(), 0)
        for target in self.targets:
            self.assertTrue((target / "output.bin").exists())
            self.assertIn(str(target), output.getvalue())
        self.assertIn("measured; dry-run", output.getvalue())
        self.git.assert_called()
        command = self.git.call_args.args[0]
        self.assertIn("--error-unmatch", command)
        self.assertIn("core.fsmonitor=false", command)
        self.assertEqual({call.args[0][-1] for call in self.git.call_args_list}, {":(literal)build", ":(literal)dist", ":(literal)htmlcov"})
        self.assertEqual(self.git.call_args.kwargs["stdout"], subprocess.DEVNULL)
        self.assertEqual(self.git.call_args.kwargs["timeout"], 10)
        self.assertEqual(self.git.call_args.kwargs["env"]["GIT_OPTIONAL_LOCKS"], "0")
        self.assertEqual(self.process_use.call_count, 3)

    def test_apply_removes_only_allowlisted_directories_and_retains_evidence(self):
        self.assertEqual(self.run_cleanup(apply=True), 0)
        for target in self.targets:
            self.assertFalse(target.exists())
        self.assertTrue((self.root / "artifacts" / "screenshot.png").exists())
        self.assertTrue((self.root / ".venv" / "state").exists())
        self.assertTrue((self.root / ".git" / "HEAD").exists())
        self.assertTrue((self.root / "src" / "module.py").exists())
        self.assertTrue((self.root / "docs" / "brand" / "logo.svg").exists())

    def test_review_refuses_changed_content_or_policy_before_removal(self):
        for change in ("content", "policy"):
            with self.subTest(change=change):
                preview = clean_generated.generated_cleanup(str(self.root), "build")
                self.assertTrue(preview["ok"])
                if change == "content":
                    (self.targets[0] / "output.bin").write_bytes(b"different")
                else:
                    self.policy["rules"][0]["instructions"] = "New project instructions."
                    self.write_policy()
                result = clean_generated.generated_cleanup(str(self.root), "build", apply=True,
                                                           expected_revision=preview["revision"])
                self.assertFalse(result["ok"])
                self.assertEqual(result["effect"], "none")
                self.assertIn("changed", result["error"])
                self.assertTrue(all(target.exists() for target in self.targets))
        preview = clean_generated.generated_cleanup(str(self.root), "build")
        result = clean_generated.generated_cleanup(str(self.root), "build", apply=True,
                                                   expected_revision=preview["revision"])
        self.assertTrue(result["ok"])
        self.assertEqual(result["removed"], [str(path) for path in self.targets])

    def test_review_refuses_a_rewrite_with_identical_file_metadata(self):
        output = self.targets[0] / "output.bin"
        initial = output.stat()
        metadata = clean_generated._entry_metadata
        frozen = metadata(initial)

        def coarse_metadata(info):
            if (info.st_dev, info.st_ino) == (initial.st_dev, initial.st_ino):
                return frozen
            return metadata(info)

        with patch.object(clean_generated, "_entry_metadata", side_effect=coarse_metadata):
            preview = clean_generated.generated_cleanup(str(self.root), "build")
            self.assertTrue(preview["ok"])
            output.write_bytes(b"different")
            self.assertEqual(output.stat().st_size, initial.st_size)
            result = clean_generated.generated_cleanup(
                str(self.root), "build", apply=True, expected_revision=preview["revision"],
            )
        self.assertFalse(result["ok"])
        self.assertEqual(result["effect"], "none")
        self.assertEqual(output.read_bytes(), b"different")
        self.assertTrue(all(target.is_dir() for target in self.targets))

    def test_review_apply_requires_a_preview_revision(self):
        result = clean_generated.generated_cleanup(str(self.root), "build", apply=True)
        self.assertFalse(result["ok"])
        self.assertEqual(result["effect"], "none")
        self.assertTrue(all(target.is_dir() for target in self.targets))
        self.git.assert_not_called()

    def test_review_retains_output_that_changes_during_isolation(self):
        preview = clean_generated.generated_cleanup(str(self.root), "build")
        remove = clean_generated.cleanup_paths.remove_checked_path

        def change_during_isolation(path, expected, *, on_isolated=None, **kwargs):
            def changed(isolated):
                (Path(isolated) / "output.bin").write_bytes(b"different")
                on_isolated(isolated)

            return remove(path, expected, on_isolated=changed if on_isolated else None, **kwargs)

        with patch.object(clean_generated.cleanup_paths, "remove_checked_path", side_effect=change_during_isolation):
            result = clean_generated.generated_cleanup(
                str(self.root), "build", apply=True, expected_revision=preview["revision"],
            )
        self.assertFalse(result["ok"])
        self.assertEqual(result["removed"], [])
        self.assertIn("changed after preflight", result["error"])
        self.assertEqual((Path(result["recovery_path"]) / "output.bin").read_bytes(), b"different")
        self.assertTrue(all(target.is_dir() for target in self.targets[1:]))

    def test_content_review_refuses_when_the_scan_budget_expires(self):
        with patch.object(clean_generated.time, "monotonic", side_effect=[0, 0, 0, 11]):
            preview = clean_generated.generated_cleanup(str(self.root), "build")
        self.assertFalse(preview["ok"])
        self.assertIn("content inspection limit", preview["error"])
        self.assertNotIn("revision", preview)
        self.assertTrue(all(target.is_dir() for target in self.targets))

    def test_active_target_blocks_the_whole_apply_before_first_removal(self):
        self.process_use.side_effect = lambda path, **kwargs: path.endswith("/dist")
        errors = StringIO()
        with redirect_stderr(errors):
            self.assertEqual(self.run_cleanup(apply=True), 1)
        self.assertIn("in use", errors.getvalue())
        self.assertTrue(all(target.exists() for target in self.targets))

    def test_hidden_daemon_descriptors_report_limited_coverage_once(self):
        def hidden(path, **kwargs):
            kwargs["on_incomplete"]()
            return False

        self.process_use.side_effect = hidden
        with redirect_stderr(StringIO()) as errors, redirect_stdout(StringIO()):
            self.assertEqual(self.run_cleanup(), 0)
        self.assertEqual(errors.getvalue().count("Open-file inspection is incomplete"), 1)
        self.assertTrue(all(target.exists() for target in self.targets))

    def test_shared_repository_is_refused_before_disposal(self):
        info = self.root.lstat()
        fields = list(info)
        fields[0] = (info.st_mode & ~0o777) | 0o755
        with patch.object(Path, "lstat", return_value=os.stat_result(fields)), redirect_stderr(StringIO()):
            self.assertEqual(self.run_cleanup(apply=True), 1)
        self.inventory.assert_not_called()
        self.assertTrue(all(target.exists() for target in self.targets))

    def test_tracked_target_is_refused(self):
        self.git.return_value = subprocess.CompletedProcess([], 0)
        errors = StringIO()
        with redirect_stderr(errors):
            self.assertEqual(self.run_cleanup(apply=True), 1)
        self.assertIn("tracked files", errors.getvalue())
        self.assertTrue(all(target.exists() for target in self.targets))
        self.inventory.assert_not_called()

    def test_nested_git_file_or_directory_blocks_preview_and_apply_before_any_removal(self):
        nested = self.targets[-1] / "cache/checkout"
        nested.mkdir(parents=True)
        work = nested / "uncommitted.txt"
        work.write_text("local work")
        marker = nested / ".git"
        for directory in (False, True):
            if directory:
                marker.mkdir()
                (marker / "HEAD").write_text("ref: refs/heads/local")
            else:
                marker.write_text("gitdir: elsewhere")
            for apply in (False, True):
                with self.subTest(directory=directory, apply=apply), redirect_stderr(StringIO()) as errors:
                    with patch.object(clean_generated.cleanup_paths, "remove_checked_path") as remove:
                        self.assertEqual(self.run_cleanup(apply=apply), 1)
                        remove.assert_not_called()
                    self.assertIn("protected content", errors.getvalue())
                    self.assertTrue(all((target / "output.bin").exists() for target in self.targets))
                    self.assertEqual(work.read_text(), "local work")
                    self.assertTrue(marker.exists())
            if directory:
                (marker / "HEAD").unlink()
                marker.rmdir()
            else:
                marker.unlink()
        self.process_use.assert_not_called()

    def test_nested_credentials_and_control_state_are_refused(self):
        nested = self.targets[-1] / "cache"
        nested.mkdir()
        for name in (".env", ".env.local", ".ssh", "credentials", ".basaltwater", ".codex", ".t3"):
            protected = nested / name
            protected.mkdir()
            (protected / "state").write_text("retain")
            with self.subTest(name=name), redirect_stderr(StringIO()) as errors:
                with patch.object(clean_generated.cleanup_paths, "remove_checked_path") as remove:
                    self.assertEqual(self.run_cleanup(apply=True), 1)
                    remove.assert_not_called()
                self.assertIn("protected content", errors.getvalue())
                self.assertEqual((protected / "state").read_text(), "retain")
                self.assertTrue(all(target.exists() for target in self.targets))
            (protected / "state").unlink()
            protected.rmdir()

    def test_protected_content_entry_and_time_limits_are_shared_across_targets(self):
        for budget, clock in ((2, [0] * 5), (50_000, [0, 0, 11])):
            with self.subTest(budget=budget), patch.object(clean_generated, "_INVENTORY_MAX_ENTRIES", budget):
                with patch.object(clean_generated.time, "monotonic", side_effect=clock):
                    with redirect_stderr(StringIO()) as errors, patch.object(clean_generated.cleanup_paths, "remove_checked_path") as remove:
                        self.assertEqual(self.run_cleanup(apply=True), 1)
                        remove.assert_not_called()
                self.assertIn("inspection limit reached", errors.getvalue())
                self.assertTrue(all((target / "output.bin").exists() for target in self.targets))

    def test_protected_content_depth_and_unreadable_directory_fail_closed(self):
        nested = self.targets[-1]
        for _ in range(25):
            nested /= "child"
            nested.mkdir()
        with redirect_stderr(StringIO()) as errors, patch.object(clean_generated.cleanup_paths, "remove_checked_path") as remove:
            self.assertEqual(self.run_cleanup(apply=True), 1)
            remove.assert_not_called()
        self.assertIn("depth limit reached", errors.getvalue())
        self.inventory.return_value = self.scan(
            home=str(self.root), paths=[str(target) for target in self.targets], max_entries=50_000, timeout=10,
        )
        self.inventory.side_effect = None
        with patch.object(clean_generated.os, "scandir", side_effect=PermissionError("unreadable directory")):
            with redirect_stderr(StringIO()) as errors, patch.object(clean_generated.cleanup_paths, "remove_checked_path") as remove:
                self.assertEqual(self.run_cleanup(apply=True), 1)
                remove.assert_not_called()
        self.assertIn("unreadable directory", errors.getvalue())
        self.assertTrue(all((target / "output.bin").exists() for target in self.targets))
        with patch.object(agent_storage_inventory, "_mounts", side_effect=[{"/": "ext4"}, IndexError()]):
            with redirect_stderr(StringIO()) as errors, patch.object(clean_generated.cleanup_paths, "remove_checked_path") as remove:
                self.assertEqual(self.run_cleanup(apply=True), 1)
                remove.assert_not_called()
        self.assertIn("mount inspection is unavailable", errors.getvalue())

    def test_symlink_target_and_incomplete_inventory_are_refused(self):
        self.targets[0].rename(self.root / "saved-build")
        self.targets[0].symlink_to(self.root / "saved-build", target_is_directory=True)
        errors = StringIO()
        with redirect_stderr(errors):
            self.assertEqual(self.run_cleanup(apply=True), 1)
        self.assertIn("symlink", errors.getvalue())
        self.assertTrue((self.root / "saved-build" / "output.bin").exists())
        self.targets[0].unlink()
        (self.root / "build").mkdir()
        (self.root / "build" / "output.bin").write_bytes(b"generated")
        for changes, message in (({"status": "partial", "issues": ["nested_mounts_skipped"]}, "nested_mounts_skipped"),
                                 ({"is_mountpoint": True}, "mountpoint"),
                                 ({"other_owner_entries": 1}, "outside the current account")):
            with self.subTest(changes=changes):
                def incomplete(**kwargs):
                    result = self.scan(**kwargs)
                    result["candidates"][1].update(changes)
                    return result

                self.inventory.side_effect = incomplete
                errors = StringIO()
                with redirect_stderr(errors):
                    self.assertEqual(self.run_cleanup(apply=True), 1)
                self.assertIn(message, errors.getvalue())
                self.assertTrue(all(target.exists() for target in self.targets))

    def test_symlink_repository_ancestor_is_refused(self):
        real_root = self.root.with_name("repo-real")
        self.root.rename(real_root)
        self.root.symlink_to(real_root, target_is_directory=True)
        errors = StringIO()
        with redirect_stderr(errors):
            self.assertEqual(self.run_cleanup(apply=True), 1)
        self.assertIn("symlink", errors.getvalue())
        self.assertTrue(all((real_root / target.name).exists() for target in self.targets))

    def test_git_and_disposal_errors_return_nonzero(self):
        self.git.side_effect = FileNotFoundError("git missing")
        errors = StringIO()
        with redirect_stderr(errors):
            self.assertEqual(self.run_cleanup(apply=True), 1)
        self.assertIn("Git preflight failed", errors.getvalue())
        self.git.side_effect = None
        self.git.return_value = subprocess.CompletedProcess([], 1)
        recovery = str(self.root / ".basaltwater-dispose-fixture/entry")
        for failure in (OSError("disposal failed"), clean_generated.cleanup_paths.CleanupPathError("disposal failed", recovery)):
            with self.subTest(failure=type(failure).__name__), patch.object(clean_generated.cleanup_paths, "remove_checked_path", side_effect=failure):
                with redirect_stderr(errors):
                    self.assertEqual(self.run_cleanup(apply=True), 1)
        self.assertIn("disposal failed", errors.getvalue())
        self.assertIn(recovery, errors.getvalue())
        self.assertTrue(all(target.exists() for target in self.targets))

    def test_only_declared_generated_rules_can_be_applied(self):
        with redirect_stderr(StringIO()):
            self.assertEqual(self.run_cleanup(apply=True, rule="missing"), 1)
            self.policy["rules"][0]["strategy"] = "agent"
            self.write_policy()
            self.assertEqual(self.run_cleanup(apply=True), 1)
        self.inventory.assert_not_called()
        self.assertTrue(all(target.exists() for target in self.targets))

    def test_nested_targets_preserve_tracked_parent_marker(self):
        (self.targets[0] / "linux").mkdir()
        (self.targets[0] / "linux/game").write_text("generated")
        (self.targets[0] / ".gdignore").write_text("keep")
        self.policy["rules"][0]["paths"] = ["build/linux"]
        self.write_policy()
        self.targets = [self.root / "build/linux"]
        self.assertEqual(self.run_cleanup(apply=True), 0)
        self.assertTrue((self.root / "build/.gdignore").exists())
        self.assertTrue((self.root / "build/output.bin").exists())



class DependencyEvictionTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = self.home / "repo"
        self.root.mkdir()
        self.git("init", "-q")
        self.targets = ["node_modules", "amplify/node_modules"]
        self.rule = {"name": "deps", "strategy": "generated", "instructions": "Rebuild each package.",
                     "paths": self.targets, "reinstall": {
                         self.targets[0]: [["npm", "ci"], ["npm", "run", "build"]],
                         self.targets[1]: [["npm", "ci"], ["npm", "run", "build:deploy"]]}}
        (self.root / ".basaltwater").mkdir()
        self.write_policy()
        (self.root / ".gitignore").write_text("node_modules/\n")
        for target, commands in self.rule["reinstall"].items():
            output = self.root / target
            (output / "demo").mkdir(parents=True)
            (output / "demo/index.js").write_text("generated")
            (output / "demo/package.json").write_text('{"name":"demo","version":"1.0.0"}')
            (output / ".bin").mkdir()
            (output / ".bin/demo").symlink_to("../demo/index.js")
            manifest = {"dependencies": {"demo": "1.0.0"}, "scripts": {commands[1][2]: "exit 1"}}
            lock = {"lockfileVersion": 3, "packages": {"": manifest, "node_modules/demo": {
                "version": "1.0.0", "integrity": "sha256-" + "A" * 43 + "="}}}
            (output.parent / "package.json").write_text(json.dumps(manifest))
            (output.parent / "package-lock.json").write_text(json.dumps(lock))
        self.git("add", ".")
        self.git("commit", "-qm", "Test package inputs")
        self.enterContext(patch.object(agent_storage_inventory, "_mounts", return_value={"/": "ext4"}))
        self.enterContext(patch("lib.agent.dependency_cleanup.effective_home", return_value=str(self.home)))
        self.usage = self.enterContext(patch("lib.agent.dependency_cleanup.shutil.disk_usage"))
        self.usage.return_value.total = 100 * 1024**3
        self.usage.return_value.free = 1024
        self.busy = self.enterContext(patch("lib.cleanup_paths.process_uses_path", return_value=False))

    def git(self, *args):
        subprocess.run(["git", "-C", str(self.root), "-c", "user.name=Test", "-c", "user.email=test@example.org",
                        *args], check=True)

    def write_policy(self):
        (self.root / ".basaltwater/cleanup.json").write_text(json.dumps(
            {"version": 1, "instructions": "Keep deployment state.", "rules": [self.rule]}))

    def check(self, **kwargs):
        return clean_generated.generated_cleanup(str(self.root), "deps", **kwargs)

    def test_root_and_nested_packages_preserve_deployment_state(self):
        keep = [self.root / "amplify" / name for name in (".config/local-env-info.json",
                "#current-cloud-backend/state.json", "team-provider-info.json", ".env")]
        for path in keep:
            path.parent.mkdir(exist_ok=True)
            path.write_text("local")
        result = self.check()
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["reinstall"], self.rule["reinstall"])
        self.assertFalse(self.check(apply=True)["ok"])
        applied = self.check(apply=True, expected_revision=result["revision"])
        self.assertTrue(applied["ok"], applied)
        self.assertEqual(applied["removed"], [str(self.root / path) for path in self.targets])
        self.assertTrue(all(path.read_text() == "local" for path in keep))
        self.assertTrue(all(not (self.root / path).exists() for path in self.targets))

    def test_deployment_steps_and_lockfiles_required_before_any_removal(self):
        preview = self.check()
        self.assertTrue(preview["ok"], preview)
        for recipe in ([], [["npm", "install"]], [["npm", "ci"]], [["npm", "ci"], ["npm", "run", "unknown"]]):
            self.rule["reinstall"][self.targets[1]] = recipe
            self.write_policy()
            self.assertFalse(self.check()["ok"])
        self.rule["reinstall"] = preview["reinstall"]
        self.write_policy()
        (self.root / "amplify/package-lock.json").unlink()
        self.assertFalse(self.check(apply=True, expected_revision=preview["revision"])["ok"])
        self.assertTrue(all((self.root / path).is_dir() for path in self.targets))

    def test_pressure_activity_and_content_are_rechecked(self):
        reviewed = self.check()
        self.assertTrue(reviewed["ok"], reviewed)
        apply = dict(apply=True, expected_revision=reviewed["revision"])
        self.usage.return_value.free = 12 * 1024**3
        self.assertIn("pressure", self.check(**apply)["error"])
        self.usage.return_value.free = 1024
        # The checkout becomes active immediately before the first rename.
        calls = []
        def active(path, **kwargs):
            if path == str(self.root):
                calls.append(path)
            return len(calls) > 1
        self.busy.side_effect = active
        self.assertIn("active", self.check(**apply)["error"])
        self.busy.side_effect = None
        (self.root / "node_modules/demo/index.js").write_text("different")
        self.assertIn("changed", self.check(**apply)["error"])
        self.assertTrue(all((self.root / path).is_dir() for path in self.targets))

    def test_reject_unpinned_inputs_unsafe_links_and_implicit_rules(self):
        link = self.root / "node_modules/.bin/demo"
        link.unlink()
        link.symlink_to("../../package.json")
        self.assertIn("link", self.check()["error"])
        link.unlink()
        lock = self.root / "package-lock.json"
        lock.write_text(lock.read_text().replace("A" * 43, "short"))
        self.git("commit", "-qam", "Incomplete lock")
        self.assertIn("Unpinned", self.check()["error"])
        self.rule.pop("reinstall")
        self.write_policy()
        self.assertIn("explicit reinstall", self.check()["error"])

    def test_reviewed_cli_and_unlisted_local_files(self):
        with redirect_stdout(StringIO()) as output:
            self.assertEqual(clean_generated.clean_generated(str(self.root), "deps", as_json=True), 0)
        preview = json.loads(output.getvalue())
        state = self.root / "amplify/node_modules/local-state"
        state.write_text("keep")
        result = self.check(apply=True, expected_revision=preview["revision"])
        self.assertFalse(result["ok"])
        self.assertTrue(state.is_file())
        self.assertTrue((self.root / "node_modules").exists())


class OwnerManagedDownloadTests(unittest.TestCase):
    def test_t3_version_directories_are_inventory_only(self):
        with tempfile.TemporaryDirectory() as home:
            root = Path(home, ".t3/tools/cloudflared")
            for version in ("2026.1.0", "2026.2.0"):
                (root / version).mkdir(parents=True)
                (root / version / "cloudflared").write_bytes(b"example")
            with patch.object(agent_storage_inventory, "_mounts", return_value={"/": "ext4"}), \
                    patch.object(agent_storage_inventory, "_ROOTS", [
                        row for row in agent_storage_inventory._ROOTS if row[1] == "t3-downloads"]):
                result = agent_storage_inventory.inspect_storage(home=home)
            row, = result["candidates"]
            self.assertEqual((row["owner"], row["cleanup_status"]), ("T3 Code", "owner_managed"))
            self.assertEqual(len(row["largest_children"]), 2)
            self.assertEqual(agent_storage_inventory._summarize_inventory(result)["candidates"][0]["owner"], "T3 Code")
            self.assertEqual(len(list(root.iterdir())), 2)


if __name__ == "__main__":
    unittest.main()

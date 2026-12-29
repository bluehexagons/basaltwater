"""Retention contracts for npx entries, Node compile caches and Yarn's global cache."""

from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from lib import developer_cache, download_cache

DAY = 86400


class DeveloperCacheTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.temporary = self.home / "system-tmp"
        self.mock("_mounts", return_value={"/": "ext4"})
        self.mock("_COMPILE_CACHE_TEMPORARY", new=(str(self.temporary),))
        self.mock("_SYSTEM_NODES", new=())
        self.low = self.mock("_low_space", return_value=False)
        self.busy = self.mock("process_uses_path", return_value=False)
        self.observed = self.mock("observed_cache_in_use", return_value=None)
        self.executables = self.mock("observed_executables", return_value=())
        self.yarn_active = self.mock("_npm_activity", return_value=False)
        self.enterContext(patch.object(download_cache, "process_uses_path", self.busy))

    def mock(self, name, **options):
        return self.enterContext(patch.object(developer_cache, name, **options))

    def write(self, path, *, days=0, content=b"data"):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        when = time.time() - days * DAY
        for target in (path, *path.parents):
            if target == self.home:
                break
            os.utime(target, (when, when))
        return path

    def reasons(self, result, key="name"):
        return {Path(item[key]).name: item["reason"] for item in result["items"]}

    def hide_open_files(self, _path, *, include_open_files=False, on_incomplete=None):
        on_incomplete()
        return False


class NpxTests(DeveloperCacheTests):
    def entry(self, digit, *, days, size=4):
        return self.write(self.home / ".npm/_npx" / (digit * 16) / "node_modules/tool/cli.js",
                          days=days, content=b"x" * size).parents[2]

    def run_npx(self, **options):
        return developer_cache.npx_cache(self.home, **{"apply": True, **options})

    def test_entries_expire_separately_and_reading_one_keeps_it(self):
        old, active, read = (self.entry(digit, days=40) for digit in "abc")
        recent = self.entry("d", days=5)
        os.utime(read / "node_modules/tool/cli.js", (time.time() - 2 * DAY, time.time() - 40 * DAY))
        (old.parent / "unfamiliar").mkdir()
        self.busy.side_effect = lambda path, **_: path == str(active)
        preview = self.run_npx(apply=False)
        self.assertEqual(self.reasons(preview), {
            old.name: "eligible", active.name: "active", read.name: "recent", recent.name: "recent"})
        self.assertTrue(old.exists())
        result = self.run_npx()
        self.assertEqual(self.reasons(result)[old.name], "removed")
        self.assertGreater(result["removed_bytes"], 0)
        self.assertEqual({path.name for path in old.parent.iterdir()},
                         {active.name, read.name, recent.name, "unfamiliar"})

    def test_hidden_processes_do_not_keep_expired_entries_but_do_stop_early_eviction(self):
        expired, idle = self.entry("a", days=40), self.entry("b", days=3)
        self.busy.side_effect = self.hide_open_files
        self.mock("NPM_NPX_CACHE_MAX_BYTES", new=0)
        self.assertEqual(self.reasons(self.run_npx()),
                         {expired.name: "removed", idle.name: "process_coverage"})
        self.observed.return_value = False
        self.assertEqual(self.reasons(self.run_npx()), {idle.name: "removed"})

    def test_size_limit_removes_the_longest_unused_entries_until_the_rest_fit(self):
        entries = [self.entry(digit, days=days, size=64 * 1024) for digit, days in (("a", 9), ("b", 6), ("c", 3), ("d", 0))]
        size = developer_cache._measure(entries[0], {}, {"/": "ext4"}).size
        self.mock("NPM_NPX_CACHE_MAX_BYTES", new=size * 2)
        self.assertEqual(list(self.reasons(self.run_npx()).values()), ["removed", "removed", "recent", "recent"])

    def test_low_space_leaves_small_caches_and_stops_once_space_recovers(self):
        first, second = self.entry("a", days=9), self.entry("b", days=6)
        self.low.side_effect = [True, False]
        self.assertEqual(set(self.reasons(self.run_npx()).values()), {"recent"})
        self.mock("USER_CACHE_PRESSURE_MIN_BYTES", new=0)
        self.assertEqual(self.reasons(self.run_npx()), {first.name: "removed", second.name: "recent"})

    def test_preview_names_packages_without_counting_as_use(self):
        entry = self.entry("a", days=40)
        manifest = self.write(entry / "package.json", days=40,
                              content=json.dumps({"_npx": {"packages": ["example-tool@1"]}}).encode())
        before = manifest.stat().st_atime_ns
        result = self.run_npx(apply=False)
        self.assertEqual(result["items"][0]["packages"], ["example-tool@1"])
        self.assertEqual(manifest.stat().st_atime_ns, before)

    def test_missing_and_linked_roots_are_left_alone(self):
        self.assertEqual(self.run_npx()["status"], "absent")
        entry = self.entry("a", days=40)
        (self.home / "linked").symlink_to(entry.parent)
        self.assertEqual(self.run_npx(root=self.home / "linked")["status"], "deferred")
        self.assertTrue(entry.exists())


class NodeCompileCacheTests(DeveloperCacheTests):
    def cache(self, version, *, days, root=None):
        root = root or self.temporary / "node-compile-cache"
        return self.write(root / f"v{version}-x64-310b2ce3-{os.getuid()}" / "entry", days=days).parent

    def run_compile(self, **options):
        return developer_cache.node_compile_caches(self.home, **{"apply": True, **options})

    def install(self, version):
        (self.home / ".nvm/versions/node" / f"v{version}").mkdir(parents=True)

    def test_obsolete_versions_are_retired_from_home_and_temporary_directories(self):
        self.install("26.15.1")
        self.executables.return_value = (
            str(self.home / ".nvm/versions/node/v26.14.0/bin/node (deleted)"), "/usr/bin/python3")
        program = self.home / ".cache/example/compile-cache"
        expected = {
            self.cache("26.13.1", days=20): "removed",
            self.cache("26.14.0", days=20): "installed",
            self.cache("26.15.0", days=3): "recent",
            self.cache("26.16.0", days=1): "latest",
            self.cache("26.15.1", days=40): "installed",
            self.cache("26.12.0", days=9, root=program): "removed",
            self.cache("26.12.1", days=8, root=program): "latest",
        }
        unfamiliar = self.write(program / "v26.12.0-custom/entry", days=90)
        before = {path: path.exists() for path in expected}
        self.assertNotIn("removed", self.reasons(self.run_compile(apply=False), "path").values())
        self.assertEqual({path: path.exists() for path in expected}, before)
        self.assertEqual({item["path"]: item["reason"] for item in self.run_compile()["items"]},
                         {str(path): reason for path, reason in expected.items()})
        self.assertEqual({path for path in expected if not path.exists()},
                         {path for path, reason in expected.items() if reason == "removed"})
        self.assertTrue(unfamiliar.exists())

    def test_last_used_cache_expires_after_a_month(self):
        path = self.cache("26.12.0", days=31)
        self.assertEqual(self.reasons(self.run_compile(), "path"), {path.name: "removed"})

    def test_version_that_starts_running_during_cleanup_is_kept(self):
        path = self.cache("26.12.0", days=60)
        running = str(self.home / ".nvm/versions/node/v26.12.0/bin/node")
        self.executables.side_effect = [(), (), (running,)]
        self.assertEqual(self.reasons(self.run_compile(), "path"), {path.name: "changed"})
        self.assertTrue(path.exists())

    def test_unidentified_node_defers_every_removal(self):
        path = self.cache("26.12.0", days=60)
        for executable, version in (("/opt/example/node", None), ("/opt/example/node (deleted)", "26.15.1")):
            with self.subTest(executable=executable):
                self.executables.return_value = (executable,)
                with patch.object(developer_cache, "_command_version", return_value=version):
                    result = self.run_compile()
                self.assertEqual((result["status"], result["issue"]), ("deferred", "node_version_unknown"))
                self.assertTrue(path.exists())
        self.executables.return_value = ("/opt/example/node",)
        with patch.object(developer_cache, "_command_version", return_value="26.12.0"):
            self.assertEqual(self.reasons(self.run_compile(), "path"), {path.name: "installed"})

    def test_command_version_accepts_only_a_plain_release(self):
        for output, version in (("v26.12.0", "26.12.0"), ("v26.12.0-nightly", None), ("", None)):
            command = self.write(self.home / "node", content=f"#!/bin/sh\necho {output}\n".encode())
            command.chmod(0o755)
            self.assertEqual(developer_cache._command_version(str(command)), version)
        self.assertIsNone(developer_cache._command_version(str(self.home / "missing")))

    def test_other_accounts_directories_are_reported_and_kept(self):
        path = self.cache("26.12.0", days=60)
        with patch.object(developer_cache.os, "geteuid", return_value=os.geteuid() + 1), \
             patch.object(developer_cache, "_local_cache"):
            self.assertEqual(self.reasons(self.run_compile(), "path"), {path.name: "other_owner"})
        self.assertTrue(path.exists())


class YarnCacheTests(DeveloperCacheTests):
    # Archive names and lockfile entries written by Yarn 4.19.
    NEEDED = {
        "lodash-npm-4.17.21-6382451519-10c0.zip": "lodash@npm:4.17.21",
        "@babel-code-frame-npm-7.24.7-315a600a58-10c0.zip": "@babel/code-frame@npm:7.24.7",
        "is-number-https-671717c1bd-10c0.zip": "is-number@https://registry.npmjs.org/is-number/-/is-number-7.0.0.tgz",
        "typescript-patch-6e159bfddb-10c0.zip": "typescript@patch:typescript@npm%3A5.4.5#optional!builtin"
                                                "<compat/typescript>::version=5.4.5&hash=5adc0c",
    }
    UNUSED = ("lodash-npm-4.17.20-c0db62021c-10c0.zip", "chalk-npm-2.4.2-3ea16dd91e-10c0.zip")

    def setUp(self):
        super().setUp()
        self.root = self.home / ".yarn/berry"
        self.metadata = self.write(self.root / "metadata/npm/registry/lodash.json", days=9)
        for index, name in enumerate((*self.NEEDED, *self.UNUSED)):
            self.write(self.root / "cache" / name, days=20 - index)
        self.project = self.home / "work/app"
        self.write(self.project / "yarn.lock", content="".join(
            f'"example":\n  resolution: "{name}"\n' for name in self.NEEDED.values()).encode())
        self.mock("USER_CACHE_PRESSURE_MIN_BYTES", new=0)
        self.low.return_value = True

    def run_yarn(self, *, apply=True):
        return developer_cache.yarn_caches(self.home, apply=apply)

    def archives(self):
        return {path.name for path in (self.root / "cache").iterdir()}

    def test_low_space_evicts_metadata_and_only_archives_no_lockfile_names(self):
        before = self.archives()
        for result in self.run_yarn(apply=False):
            self.assertGreater(result["candidate_bytes"], 0)
        self.assertEqual(self.archives(), before)
        metadata, archives = self.run_yarn()
        self.assertEqual(self.reasons(metadata), {"metadata": "removed"})
        self.assertFalse(self.metadata.exists())
        self.assertEqual({item["reason"]: item["count"] for item in archives["items"]},
                         {"project": len(self.NEEDED), "removed": len(self.UNUSED)})
        self.assertGreater(archives["removed_bytes"], 0)
        self.assertEqual(self.archives(), set(self.NEEDED))

    def test_enough_space_keeps_everything_without_scanning_projects(self):
        self.low.return_value = False
        with patch.object(developer_cache, "_yarn_projects", side_effect=AssertionError):
            results = self.run_yarn()
        self.assertEqual([self.reasons(result) for result in results],
                         [{"yarn-metadata": "space_available"}, {"yarn-archives": "space_available"}])
        self.assertTrue(self.metadata.exists())

    def test_eviction_starts_with_the_longest_unused_archive_and_stops_when_space_recovers(self):
        self.low.side_effect = [True, True, False]
        _, archives = self.run_yarn()
        self.assertEqual({item["reason"]: item["count"] for item in archives["items"]},
                         {"project": len(self.NEEDED), "removed": 1, "space_available": 1})
        self.assertEqual(self.archives(), {*self.NEEDED, self.UNUSED[1]})

    def test_offline_settings_and_keep_file_disable_eviction(self):
        before = self.archives()
        for path, content in ((self.home / ".yarnrc.yml", b"enableNetwork: false\n"),
                              (self.project / ".yarnrc.yml", b"nodeLinker: pnp\nenableOfflineMode: true\n"),
                              (self.root / ".basaltwater-keep", b"")):
            with self.subTest(path=path.name):
                self.write(path, content=content)
                self.assertEqual({result["status"] for result in self.run_yarn()}, {"disabled"})
                path.unlink()
        self.assertEqual(self.archives(), before)
        self.assertTrue(self.metadata.exists())

    def test_incomplete_project_evidence_defers_eviction(self):
        before = self.archives()
        nested = self.home / "remote"
        nested.mkdir()
        cases = {
            "project_scan_limit": patch.object(developer_cache, "_YARN_SCAN_ENTRIES", 1),
            "nonlocal_project": patch.object(developer_cache, "_mounts", return_value={"/": "ext4", str(nested): "nfs4"}),
            "unreadable_lockfile": patch.object(developer_cache, "_YARN_RESOLUTION", developer_cache.re.compile('(example)')),
        }
        for issue, incomplete in cases.items():
            with self.subTest(issue=issue), incomplete:
                self.assertEqual({(result["status"], result["issue"]) for result in self.run_yarn()}, {("deferred", issue)})
        self.assertEqual(self.archives(), before)

    def test_running_yarn_or_hidden_open_files_prevent_eviction(self):
        before = self.archives()
        self.yarn_active.return_value = True
        self.assertIn("active", self.reasons(self.run_yarn()[0]).values())
        self.yarn_active.return_value = False
        self.busy.side_effect = self.hide_open_files
        self.assertIn("process_coverage", self.reasons(self.run_yarn()[0]).values())
        self.assertEqual(self.archives(), before)

    def test_dependencies_and_hidden_home_directories_are_not_scanned_for_lockfiles(self):
        extra = '  resolution: "lodash@npm:4.17.20"\n'.encode()
        for parent in ("work/app/node_modules/example", ".example/project"):
            self.write(self.home / parent / "yarn.lock", content=extra)
        self.run_yarn()
        self.assertEqual(self.archives(), set(self.NEEDED))
        self.write(self.root / "cache" / self.UNUSED[0], days=20)
        self.write(self.home / ".t3/worktrees/example/yarn.lock", content=extra)
        self.run_yarn()
        self.assertEqual(self.archives(), {*self.NEEDED, self.UNUSED[0]})


if __name__ == "__main__":
    unittest.main()

"""Retention contracts for shared browser and Node caches."""

from __future__ import annotations

import argparse
from contextlib import contextmanager, redirect_stderr, redirect_stdout
import hashlib
from io import StringIO
import json
import os
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from lib import download_cache, playwright_cache
from lib.agent import storage_inventory as agent_storage_inventory
from lib.node_runtime_ownership import runtime_lock


class DownloadRetentionTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name)
        self.cache = self.home / ".cache/ms-playwright"
        self.prefix = self.home / "opt/mcp"
        self.stable = self.home / "opt/stable"
        self.nvm = self.home / ".nvm"
        self.old = time.time() - 20 * 86400
        self.mock(playwright_cache, "_PREFIXES", new=(self.prefix, self.stable))
        self.running = self.mock(playwright_cache, "process_uses_path", return_value=False)
        self.busy = self.mock(download_cache, "process_uses_path", return_value=False)
        self.observed = self.mock(download_cache, "observed_cache_in_use", return_value=False)
        self.mounts = self.mock(download_cache, "_mounts", return_value={"/": "ext4"})

    def mock(self, module, name, **args):
        target = patch.object(module, name, **args)
        self.addCleanup(target.stop)
        return target.start()

    def manifest(self, root, revision):
        core = root / "node_modules/playwright-core"
        core.mkdir(parents=True)
        version = f"1.{revision}.0"
        (core / "package.json").write_text(json.dumps({"name": "playwright-core", "version": version}))
        rows = [{"name": engine, "revision": str(revision)}
                for engine in ("chromium", "chromium-headless-shell", "firefox", "ffmpeg")]
        (core / "browsers.json").write_text(json.dumps({"browsers": rows}))
        return core

    def register(self, core):
        value = os.fsencode(core)
        key = hashlib.sha1(value, usedforsecurity=False).hexdigest()
        link = self.cache / ".links" / key
        link.parent.mkdir(exist_ok=True)
        link.write_bytes(value)
        return link

    def payload(self, name):
        root = self.cache / name
        exe = root / playwright_cache._EXECUTABLES[name.split("-")[0]]
        exe.parent.mkdir(parents=True)
        exe.write_bytes(b"example")
        exe.chmod(0o755)
        (root / "INSTALLATION_COMPLETE").touch()
        for path in (*root.rglob("*"), root):
            os.utime(path, (self.old, self.old))
        return root

    def browsers(self):
        for revision in (8, 9, 10):
            release = self.prefix if revision == 8 else self.prefix / f"releases/1.{revision}.0"
            self.payload(f"chromium-{revision}")
            self.register(self.manifest(release, revision))
        (self.prefix / "current").symlink_to("releases/1.10.0")
        (self.cache / ".basaltwater-chromium-1.8.0.installed").write_text("1.8.0\n")
        return self.cache / "chromium-8"

    def node(self, version, arch="x64"):
        name = f"node-v{version}-linux-{arch}"
        path = self.nvm / ".cache/bin" / name / (name + ".tar.xz")
        path.parent.mkdir(parents=True)
        path.write_bytes(b"\xfd7zXZ\0example")
        os.utime(path, (self.old, self.old))
        return path

    def archives(self):
        paths = [self.node(f"24.{minor}.0") for minor in (8, 9, 10)]
        with runtime_lock(self.nvm):
            pass
        return paths

    def inspect(self, *, apply=True):
        return download_cache.download_caches(str(self.home), apply=apply)

    def reasons(self, result):
        return {item["name"]: item["reason"] for item in result["items"]}

    def test_preview_then_prune_only_confirmed_superseded_payloads(self):
        old = self.browsers()
        self.register(self.prefix / ".playwright-stage-12345678/package/node_modules/playwright-core")
        for name in ("chromium-7", "ffmpeg-8", "ffmpeg-10", "chromium_headless_shell-8", "firefox-8"):
            self.payload(name)
        before = set(self.cache.rglob("*"))
        preview, absent = self.inspect(apply=False)
        self.assertEqual(absent["status"], "absent")
        self.assertEqual(set(self.cache.rglob("*")), before)
        self.assertEqual(self.reasons(preview), {
            "chromium-7": "unmanaged", "chromium-8": "eligible", "chromium-9": "managed",
            "chromium-10": "managed", "ffmpeg-8": "eligible", "ffmpeg-10": "managed",
            "chromium_headless_shell-8": "no_replacement", "firefox-8": "unmanaged",
        })
        applied, _ = self.inspect()
        self.assertEqual(applied["removed_bytes"], preview["candidate_bytes"])
        self.assertGreater(applied["removed_bytes"], 0)
        self.assertFalse(old.exists())
        self.assertFalse((self.cache / "ffmpeg-8").exists())
        self.assertFalse((self.cache / "__dirlock").exists())
        self.assertEqual(self.inspect()[0]["candidate_bytes"], 0)

    def test_shared_runtime_running_server_and_external_registration(self):
        old = self.browsers()
        self.running.return_value = True
        self.assertEqual(self.reasons(self.inspect()[0])[old.name], "managed")
        self.running.return_value = False
        registration = self.register(self.manifest(self.home / "outside", 8))
        self.assertEqual(self.reasons(self.inspect()[0])[old.name], "registered")
        registration.unlink()
        self.manifest(self.stable, 8)
        self.assertEqual(self.reasons(self.inspect()[0])[old.name], "managed")
        self.assertTrue(old.exists())

    def test_unregistered_project_appearing_during_cleanup(self):
        old = self.browsers()
        def install(cache):
            self.manifest(self.home / "repos/game", 8)
            return False

        self.observed.side_effect = install
        self.assertEqual(self.reasons(self.inspect()[0])[old.name], "changed")
        self.observed.side_effect = None
        self.assertEqual(self.reasons(self.inspect()[0])[old.name], "project")
        self.assertTrue(old.exists())

    def test_package_symlink_protects_revision_and_bin_shim_is_not_a_package(self):
        old = self.browsers()
        modules = self.home / "repos/game/node_modules"
        (modules / ".bin").mkdir(parents=True)
        core = self.manifest(self.home / "repos/packages", 8)
        package = core.rename(core.parent.parent / "local-core")
        (package / "cli.js").touch()
        (modules / "playwright-core").symlink_to(package)
        (modules / ".bin/playwright-core").symlink_to(package / "cli.js")
        self.assertEqual(self.reasons(self.inspect()[0])[old.name], "project")
        self.assertTrue(old.exists())

    def test_ambiguous_or_concurrent_inventory_defers(self):
        old = self.browsers()
        opt_out = self.cache / ".basaltwater-keep"
        opt_out.touch()
        self.assertEqual(self.inspect()[0]["status"], "disabled")
        opt_out.unlink()
        for name in ("__dirlock", ".links/invalid"):
            with self.subTest(name=name):
                path = self.cache / name
                path.touch()
                self.assertEqual(self.inspect()[0]["status"], "deferred")
                path.unlink()
                self.assertTrue(old.exists())
        self.mounts.return_value[str(old)] = "ext4"
        self.assertEqual(self.inspect()[0]["issue"], "unsafe_mount")
        self.assertTrue(old.exists())
        del self.mounts.return_value[str(old)]
        self.mounts.return_value[str(self.cache)] = "cifs"
        self.assertEqual(self.inspect()[0]["issue"], "unsafe_mount")
        self.assertTrue(old.exists())

    def test_a_cache_supplied_by_a_data_disk_is_pruned(self):
        old = self.browsers()
        self.mounts.return_value[str(self.cache)] = "ext4"
        self.assertEqual(self.inspect()[0]["status"], "applied")
        self.assertFalse(old.exists())

    def test_registration_inside_install_lock_is_rechecked(self):
        old = self.browsers()
        core = self.manifest(self.home / "outside", 8)
        original = download_cache.remove_checked_path

        def race(*args, **kwargs):
            self.assertTrue((self.cache / "__dirlock").is_dir())
            self.register(core)
            return original(*args, **kwargs)

        with patch.object(download_cache, "remove_checked_path", side_effect=race):
            self.assertEqual(self.reasons(self.inspect()[0])[old.name], "changed")
        self.assertTrue(old.exists())

    def test_recent_linked_incomplete_and_unmarked_browsers_survive(self):
        old = self.browsers()
        os.utime(old)
        self.assertEqual(self.reasons(self.inspect()[0])[old.name], "recent")
        (old / "chrome-linux64/link").symlink_to(self.home)
        os.utime(old, (self.old, self.old))
        self.assertEqual(self.reasons(self.inspect()[0])[old.name], "unverified_payload")
        (old / "INSTALLATION_COMPLETE").unlink()
        os.utime(old, (self.old, self.old))
        self.assertEqual(self.inspect()[0]["status"], "deferred")
        (self.cache / ".basaltwater-chromium-1.8.0.installed").unlink()
        self.assertEqual(self.reasons(self.inspect()[0])[old.name], "unmanaged")
        self.assertTrue(old.exists())

    def test_activity_after_inventory_and_missing_process_coverage(self):
        old = self.browsers()
        self.busy.side_effect = [False, True]
        self.assertEqual(self.reasons(self.inspect()[0])[old.name], "changed")
        self.observed.return_value = None

        def denied(*args, **kwargs):
            kwargs["on_incomplete"]()
            return False

        self.busy.side_effect = denied
        self.assertEqual(self.reasons(self.inspect()[0])[old.name], "process_coverage")
        self.observed.return_value = True
        self.assertEqual(self.reasons(self.inspect()[0])[old.name], "active")
        self.assertTrue(old.exists())

    def test_lost_observer_or_expired_installer_lock_preserves_candidate(self):
        old = self.browsers()
        self.observed.side_effect = [False, OSError("lost observer")]
        self.assertEqual(self.reasons(self.inspect()[0])[old.name], "changed")
        self.observed.side_effect = None
        def expire(cache):
            with playwright_cache.browser_lock(cache):
                yield lambda: False

        with patch.object(download_cache, "browser_lock", contextmanager(expire)):
            self.assertEqual(self.reasons(self.inspect()[0])[old.name], "changed")
        self.assertTrue(old.exists())

    def test_node_retains_installed_recent_separate_lines_and_unknown_files(self):
        old, previous, current = self.archives()
        installed = self.node("24.1.0")
        (self.nvm / "versions/node/v24.1.0").mkdir(parents=True)
        recent = self.node("24.2.0")
        recent.touch()
        unrelated = self.node("24.3.0")
        (unrelated.parent / "README").touch()
        invalid = self.node("24.4.0")
        invalid.write_bytes(b"unexpected")
        os.utime(invalid, (self.old, self.old))
        other = self.node("26.1.0")
        arm = self.node("24.1.0", arch="arm64")

        def observe(cache):
            self.assertEqual(cache, "nvm-downloads")
            # The worker's own open archive parent would block the whole cache.
            self.assertFalse(any(old.parent == fd.resolve() for fd in Path("/proc/self/fd").iterdir()))
            return False

        self.observed.side_effect = observe
        _, result = self.inspect()
        self.assertEqual(self.reasons(result)[old.parent.name], "removed")
        self.assertFalse(old.exists())
        for path in (previous, current, installed, recent, unrelated, invalid, other, arm):
            self.assertTrue(path.exists(), path)

    def test_missing_or_contended_runtime_lock_never_creates_or_deletes(self):
        old, *_ = self.archives()
        with runtime_lock(self.nvm):
            self.assertEqual(self.inspect()[1]["status"], "deferred")
        lock = self.nvm / ".basaltwater-runtime.lock"
        lock.unlink()
        self.assertEqual(self.inspect(apply=False)[1]["status"], "deferred")
        self.assertFalse(lock.exists())
        self.assertTrue(old.exists())

    def test_failed_isolation_is_reported_and_does_not_block_other_cache(self):
        old = self.browsers()
        archive, *_ = self.archives()
        with patch.object(download_cache, "_verify_browser", side_effect=OSError("changed")):
            result, node = self.inspect()
        self.assertEqual(result["status"], "failed")
        self.assertTrue(Path(result["recovery_path"]).is_dir())
        self.assertFalse(old.exists())
        self.assertEqual(node["status"], "applied")
        self.assertFalse(archive.exists())

    def test_cli_is_read_only(self):
        old = self.browsers()
        parser = argparse.ArgumentParser()
        agent_storage_inventory.add_storage_parser(parser.add_subparsers())
        args = parser.parse_args(["storage", "downloads", "--json"])
        out = StringIO()
        developer = {"cache": "npx", "status": "ready", "items": [], "candidate_bytes": 0, "removed_bytes": 0}
        with patch.object(agent_storage_inventory.pwd, "getpwuid", return_value=SimpleNamespace(pw_dir=str(self.home))), \
             patch("lib.developer_cache.developer_caches", return_value=[developer]) as developer_caches, redirect_stdout(out):
            self.assertEqual(agent_storage_inventory.run_storage_command(args), 0)
        developer_caches.assert_called_once_with(str(self.home))
        report = json.loads(out.getvalue())
        self.assertEqual(report["caches"][-1], developer)
        self.assertTrue(report["read_only"])
        self.assertEqual(self.reasons(report["caches"][0])[old.name], "eligible")
        self.assertTrue(old.exists())
        with redirect_stderr(StringIO()), self.assertRaises(SystemExit):
            parser.parse_args(["storage", "downloads", "--apply"])

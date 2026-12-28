"""Stop a release transaction before each of its filesystem changes.

Process death runs no recovery code. Whatever is on disk must keep the site
available and tell the next deployment, or an operator, what to do.
"""

from __future__ import annotations

import contextlib
import io
from itertools import count, product
import json
import os
from pathlib import Path
import tempfile
import unittest
from subprocess import CompletedProcess
from unittest.mock import patch

import lib.atomic_io as atomic_io
import lib.deployment as deployment
from lib.operation_state import OperationStateError, OperationStateStore
from lib.project_manifest import parse_manifest

MUTATIONS = ("fsync", "link", "mkdir", "rename", "replace", "rmdir", "unlink")
MANIFEST = parse_manifest({"version": 1, "components": [
    {"name": "site", "type": "static", "domain": "example.test", "output": "."},
]})


class Killed(BaseException):
    """Not an Exception, so no recovery handler can treat it as a failure."""


class Interruption:
    """Let ``allowed`` filesystem changes through and refuse every later one."""

    def __init__(self, allowed: int):
        self.allowed = allowed
        self.reached = False

    def guard(self, function):
        def call(*args, **kwargs):
            if self.allowed == 0:
                self.reached = True
                raise Killed
            self.allowed -= 1
            return function(*args, **kwargs)
        return call

    @contextlib.contextmanager
    def active(self):
        with contextlib.ExitStack() as stack:
            for name in MUTATIONS:
                stack.enter_context(patch.object(os, name, self.guard(getattr(os, name))))
            stack.enter_context(patch.object(atomic_io, "_renameat2", self.guard(atomic_io._renameat2)))
            yield


class TestInterruptedRelease(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.source = self.root / "source"
        self.source.mkdir()
        (self.root / "units").mkdir()
        for replacement in (
            patch("lib.managed_storage.operation_guard", return_value=contextlib.nullcontext()),
            patch.object(deployment, "run", side_effect=lambda command, **kwargs: CompletedProcess(command, 0, "", "")),
            patch.object(deployment, "SYSTEMD_UNIT_DIR", str(self.root / "units")),
            patch.object(deployment.DeploymentOrchestrator, "_ensure_build_user"),
            patch.object(deployment.DeploymentOrchestrator, "_prepare_build_toolchain"),
        ):
            replacement.start()
            self.addCleanup(replacement.stop)

    def deploy(self, kind: str, base: Path, content: str) -> None:
        for name in ("index.html", "app.js"):
            (self.source / name).write_text(content)
        orchestrator = deployment.DeploymentOrchestrator(base_dir=str(base))
        args = (str(self.source), None, "/site", "https://example.test/site.git", content)
        with contextlib.redirect_stdout(io.StringIO()):
            if kind == "static":
                orchestrator.deploy_from_archive(*args)
            else:
                orchestrator.deploy_manifest(MANIFEST, *args, keep_source=True)

    def interruptions(self, kind: str, *, reject: bool = False):
        """Yield the state left by stopping before each change of one release."""
        for allowed in count():
            base = self.root / f"{kind}-{allowed}-{reject}"
            self.deploy(kind, base, "old")
            interruption = Interruption(allowed)
            failure = patch.object(deployment, "save_deployment_metadata", side_effect=OSError("rejected"))
            with failure if reject else contextlib.nullcontext(), interruption.active():
                with contextlib.suppress(Killed, OSError):
                    self.deploy(kind, base, "new")
            if not interruption.reached:
                self.assertGreater(allowed, 20, "The release must cross many changes")
                return
            markers = [record for path in (base / ".basaltwater_shared" / "site").glob("*-operation.json")
                       if (record := OperationStateStore(str(path)).load())]
            self.assertLessEqual(len(markers), 1)
            with self.subTest(allowed=allowed, phase=markers[0].phase if markers else None):
                yield base, markers[0] if markers else None

    def contents(self, tree: Path) -> set[str]:
        return {(tree / name).read_text() for name in ("index.html", "app.js")}

    def private_trees(self, base: Path) -> list[Path]:
        return sorted(base.glob(".site.*"))

    def assert_next_release_is_safe(self, kind, base, marker):
        if marker is None:
            self.deploy(kind, base, "next")
            self.assertEqual(self.contents(base / "site"), {"next"})
            self.assertEqual(self.private_trees(base), [])
            return
        recorded = {marker.context.get(key) for key in ("staging_path", "workspace_path", "backup_path", "failed_path")}
        self.assertLessEqual({str(path) for path in self.private_trees(base)}, recorded)
        before = self.private_trees(base)
        with self.assertRaisesRegex(OperationStateError, "Unfinished"):
            self.deploy(kind, base, "next")
        self.assertEqual(self.private_trees(base), before)

    def assert_previous_release_is_identified(self, base, marker):
        """The recorded inode tells both whole trees apart under any name."""
        if marker is None or "release_inode" not in marker.context:
            return
        trees = [tree for tree in (base / "site", *self.private_trees(base)) if tree.is_dir()]
        previous = [tree for tree in trees if tree.stat().st_ino != marker.context["release_inode"]]
        self.assertEqual([self.contents(tree) for tree in previous], [{"old"}])

    def test_site_stays_whole_and_available_at_every_change(self):
        for kind in ("static", "manifest"):
            for base, marker in self.interruptions(kind):
                self.assertIn(self.contents(base / "site"), ({"old"}, {"new"}))
                self.assert_previous_release_is_identified(base, marker)
                self.assert_next_release_is_safe(kind, base, marker)

    def test_filesystem_without_swap_support_only_interrupts_activation(self):
        with patch.object(deployment, "exchange_paths", return_value=False):
            for kind in ("static", "manifest"):
                missing = 0
                for base, marker in self.interruptions(kind):
                    if (base / "site").exists():
                        self.assertIn(self.contents(base / "site"), ({"old"}, {"new"}))
                    else:
                        missing += 1
                        self.assertEqual(marker.phase, "activating")
                        self.assertEqual(self.contents(Path(marker.context["backup_path"])), {"old"})
                    self.assert_previous_release_is_identified(base, marker)
                    self.assert_next_release_is_safe(kind, base, marker)
                self.assertGreater(missing, 0)

    def test_interrupted_rollback_keeps_the_previous_release_identified(self):
        for kind in ("static", "manifest"):
            for base, marker in self.interruptions(kind, reject=True):
                self.assert_previous_release_is_identified(base, marker)
                if marker is None:
                    self.assertEqual(self.contents(base / "site"), {"old"})
                self.assert_next_release_is_safe(kind, base, marker)

    def test_cleanup_keeps_trees_when_an_operator_chose_another_release(self):
        for kind, reject in product(("static", "manifest"), (False, True)):
            kept = 0
            for base, marker in self.interruptions(kind, reject=reject):
                trees = self.private_trees(base)
                if marker is not None or not trees:
                    continue
                # Publish a tree that the last result does not describe.
                last = next((base / ".basaltwater_shared" / "site").glob("*.last.json"))
                record = json.loads(last.read_text())
                record["operation"]["context"]["release_inode"] = (
                    (base / "site").stat().st_ino if reject else (base / "site").stat().st_ino + 1)
                last.write_text(json.dumps(record))
                kept += 1
                self.deploy(kind, base, "next")
                self.assertEqual(self.private_trees(base), trees)
            self.assertGreater(kept, 0)

    def test_cleanup_ignores_unsafe_and_unreadable_results(self):
        base = self.root / "www"
        self.deploy("static", base, "old")
        last = base / ".basaltwater_shared" / "site" / "static-operation.json.last.json"
        record = json.loads(last.read_text())
        other = base / "other"
        other.mkdir()
        linked = base / ".site.previous-link"
        for candidate in (other, base / ".site.previous-x" / ".." / "other", linked):
            with self.subTest(candidate=candidate):
                linked.unlink(missing_ok=True)
                linked.symlink_to(other)
                record["operation"]["context"].update(
                    backup_path=str(candidate), release_inode=(base / "site").stat().st_ino)
                last.write_text(json.dumps(record))
                self.deploy("static", base, "next")
                self.assertTrue(other.is_dir())
                self.assertTrue(linked.is_symlink())
        for content in ("{", "[]", '{"operation": []}', '{"outcome": "succeeded", "operation": {"context": null}}'):
            with self.subTest(content=content):
                last.write_text(content)
                self.deploy("static", base, "next")


if __name__ == "__main__":
    unittest.main()

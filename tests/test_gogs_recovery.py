"""Published Git snapshot, guarded bootstrap and cold LFS recovery checks."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from lib import gogs_recovery as recovery
from lib.gogs_recovery import PublishedRefs
from lib.gogs_repository import configure_github_gogs_repository, validate_mirror_ref


GOGS = "https://git.example.test/team/project.git"
OID = "a" * 40
MAIN = {"refs/heads/main": OID}


class TestGogsRecovery(unittest.TestCase):
    def test_native_name_validation_rejects_unsafe_refspecs(self):
        for invalid in ("../branch", "topic:refs/heads/main", "bad*name", "bad\nname", "a.lock"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                validate_mirror_ref(invalid)

    def test_symbolic_head_and_annotated_tag(self):
        advertisement = (
            f"ref: refs/heads/main\tHEAD\n{OID}\tHEAD\n{OID}\trefs/heads/main\n"
            f"{'b' * 40}\trefs/tags/v1\n{OID}\trefs/tags/v1^{{}}\n"
        )
        with patch.object(recovery, "run_git", return_value=advertisement):
            result = recovery.published_refs(Path("."), "origin")
        self.assertEqual(result, PublishedRefs("main", MAIN | {"refs/tags/v1": "b" * 40}))

    def test_unexpected_or_rewritten_remote_rejected_before_network(self):
        for resolved in ("https://other.invalid/team/project.git", GOGS + "\n" + GOGS):
            with patch.object(recovery, "run_git", side_effect=[GOGS, resolved]):
                with self.assertRaises(ValueError):
                    recovery.remote_url(Path("."), "gogs")
        with patch.dict(os.environ, {"GIT_SSL_NO_VERIFY": "1"}), self.assertRaises(ValueError):
            recovery.verify_repository(".")

    def test_divergent_or_extra_refs_block_seed_and_recovery(self):
        for changes in ({"refs/heads/main": "f" * 40}, {"refs/tags/extra": "c" * 40}):
            pairs = [PublishedRefs("main", MAIN), PublishedRefs("main", MAIN | changes)]
            with (
                patch.object(recovery, "remote_url", return_value=GOGS),
                patch.object(recovery, "published_refs", side_effect=pairs * 2),
                patch.object(recovery, "run_git") as git,
                patch.object(recovery, "recover_assets") as recover,
            ):
                with self.assertRaisesRegex(RuntimeError, "different refs"):
                    recovery.seed_repository(Path("."), "gogs", GOGS, "main")
                with self.assertRaisesRegex(RuntimeError, "differ"):
                    recovery.verify_repository(".")
                git.assert_not_called()
                recover.assert_not_called()

    def test_missing_default_is_not_a_successful_restore(self):
        with (
            patch.object(recovery, "remote_url", return_value=GOGS),
            patch.object(recovery, "published_refs", side_effect=[
                PublishedRefs("main", MAIN), PublishedRefs(None, MAIN),
            ]),
            self.assertRaisesRegex(RuntimeError, "HEAD"),
        ):
            recovery.verify_repository(".")

    def test_independent_hash_check_rejects_tampering_symlinks_and_wrong_size(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            path = root / "asset"
            record = {
                "name": "asset", "size": 4, "oid_type": "sha256",
                "oid": hashlib.sha256(b"data").hexdigest(),
            }
            listing = json.dumps({"files": [record]})
            for contents in (b"oops", b"too long"):
                path.write_bytes(contents)
                with self.assertRaises(RuntimeError):
                    recovery._check_assets(root, listing)
            path.unlink()
            (root / "target").write_bytes(b"data")
            path.symlink_to("target")
            with self.assertRaises(RuntimeError):
                recovery._check_assets(root, listing)
            self.assertEqual(recovery._check_assets(root, '{"files":null}')["objects"], 0)

    def test_failed_pull_cleans_temporary_checkout_and_skips_success_report(self):
        created = []

        def run(root, *args, **kwargs):
            if "ls-remote" in args:
                return GOGS
            if "clone" in args:
                clone = Path(args[-1])
                clone.mkdir()
                created.append(clone)
            if "rev-parse" in args:
                return OID
            if "pull" in args:
                raise RuntimeError("missing object")
            return ""

        with (
            patch.object(recovery, "_url_setting", return_value=""),
            patch.object(recovery, "run_git", side_effect=run),
            self.assertRaisesRegex(RuntimeError, "missing object"),
        ):
            recovery.recover_assets(Path("."), GOGS, OID)
        self.assertFalse(created[0].parent.exists())


@unittest.skipUnless(shutil.which("git-lfs"), "native Git LFS fixture requires git-lfs")
class TestGogsFileTransport(unittest.TestCase):
    def test_hook_preflight_accepts_lfs_and_preserves_custom_hooks(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_ALLOW_PROTOCOL": "file",
        }):
            root = Path(directory).resolve()
            subprocess.run(["git", "init", "--quiet", str(root)], check=True)
            args = str(root), "https://github.com/team/project.git", GOGS
            configure_github_gogs_repository(*args)
            hooks = root / ".git/hooks"
            self.assertTrue((hooks / "pre-push").is_file())
            configure_github_gogs_repository(*args, dry_run=True)
            (hooks / "pre-push").write_text("# custom hook")
            (hooks / "post-merge").unlink()
            before = (root / ".git/config").read_bytes()
            for preview in (True, False):
                with self.assertRaisesRegex(ValueError, "git lfs update --manual"):
                    configure_github_gogs_repository(*args, dry_run=preview)
                self.assertEqual((hooks / "pre-push").read_text(), "# custom hook")
                self.assertFalse((hooks / "post-merge").exists())
                self.assertEqual(before, (root / ".git/config").read_bytes())

    def test_clean_preview_leaves_no_cache_and_does_not_refresh_index(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_ALLOW_PROTOCOL": "file",
        }):
            root = Path(directory).resolve()
            git = ["git", "-C", str(root)]
            subprocess.run([*git, "init", "--quiet"], check=True)
            tracked = root / "file"
            tracked.write_text("example")
            subprocess.run([*git, "add", "file"], check=True)
            subprocess.run([*git, "-c", "user.name=Alice", "-c", "user.email=alice@example.test",
                            "commit", "--quiet", "-m", "first"], check=True)
            os.utime(tracked, (1, 1))
            index = root / ".git/index"
            before = index.read_bytes()
            configure_github_gogs_repository(
                str(root), "https://github.com/team/project.git", GOGS, dry_run=True,
            )
            self.assertEqual(before, index.read_bytes())
            self.assertFalse((root / ".git/lfs").exists())

    def test_seed_published_snapshot_and_recover_without_source_cache(self):
        """Substitute disposable file transports for HTTPS, retaining native Git and LFS."""
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_ALLOW_PROTOCOL": "file", "GIT_TERMINAL_PROMPT": "0",
        }):
            base = Path(directory).resolve()
            work = base / "project"
            source = base / "source.git"
            mirror = base / "mirror.git"

            def git(*args):
                result = subprocess.run(
                    ["git", *args], text=True, capture_output=True, cwd=base, check=True,
                )
                return result.stdout.strip()

            for remote in (source, mirror):
                git("init", "--bare", "--initial-branch=main", str(remote))
            git("init", "--initial-branch=main", str(work))

            def local(*args):
                return git("-C", str(work), *args)

            local("config", "user.name", "Alice")
            local("config", "user.email", "alice@example.test")
            local("lfs", "install", "--local")
            local("remote", "add", "origin", source.as_uri())
            local("remote", "add", "gogs", mirror.as_uri())
            local("config", "remote.gogs.pushurl", mirror.as_uri())
            local("lfs", "track", "*.asset")
            for name in ("one.asset", "two.asset"):
                (work / name).write_bytes(b"original")
            local("add", ".")
            local("commit", "-m", "Publish assets")
            local("tag", "-a", "v1+linux", "-m", "first")
            local("branch", "feature/traducción")
            # GitHub holds only the pointers.
            local("push", "--no-verify", "origin", "main", "feature/traducción", "v1+linux")
            local("branch", "local-only")
            local("tag", "unpublished")
            (work / "one.asset").write_bytes(b"local edit")
            local("commit", "-am", "Unpublished revision")
            real_git = recovery.run_git

            def file_transport(root, *args, **kwargs):
                args = tuple(arg.replace(GOGS + "/info/lfs", mirror.as_uri()) for arg in args)
                return real_git(root, *args, **kwargs)

            with (
                patch.object(recovery, "remote_url", return_value=GOGS),
                patch.object(recovery, "run_git", side_effect=file_transport),
            ):
                self.assertEqual(recovery.seed_repository(work, "gogs", GOGS, "main"), 3)
                self.assertEqual(recovery.seed_repository(work, "gogs", GOGS, "main"), 0)
                self.assertEqual(recovery.published_refs(work, "gogs"), recovery.published_refs(work, "origin"))
            self.assertFalse((source / "lfs" / "objects").exists())
            self.assertEqual(len(list((mirror / "lfs" / "objects").glob("*/*/*"))), 1)
            # The file adapter runs both ends under the same Git config, so let
            # each disposable repository use its own default .git/lfs directory.
            with patch.object(recovery, "remote_url", return_value=mirror.as_uri()), patch.object(
                recovery, "_recovery_settings",
                return_value=["-c", f"lfs.url={mirror.as_uri()}"],
            ):
                result = recovery.verify_repository(str(work))
            self.assertEqual(result["lfs"], {"paths": 2, "objects": 1, "bytes": 8})
            self.assertEqual(result["revision"], local("rev-parse", "v1+linux^{}"))
            self.assertEqual((result["branches"], result["tags"]), (2, 1))
            self.assertEqual((work / "one.asset").read_bytes(), b"local edit")

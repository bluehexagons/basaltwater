"""Security tests for shared release installation helpers."""

from __future__ import annotations

import hashlib
import errno
import json
import os
import shlex
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from lib import release_management as releases
from lib.release_management import (
    fetch_latest_verified_github_release_asset,
    install_binary_release,
    load_json_state,
    validate_release_download_url,
    validate_release_sha256_digest,
    validate_release_tag,
)
from lib.state_read import StateReadError


class TestGitHubReleaseLookup(unittest.TestCase):
    @patch("lib.release_management.time.sleep")
    @patch("lib.release_management.run")
    def test_retries_network_and_service_failures_with_fresh_response(self, run, sleep):
        run.side_effect = [
            SimpleNamespace(returncode=28, stderr="000:::", stdout="partial"),
            SimpleNamespace(returncode=22, stderr="503:::", stdout=""),
            SimpleNamespace(returncode=0, stderr="200:12::", stdout='[{"tag_name":"v1"}]'),
        ]
        self.assertEqual(releases.fetch_github_releases("example/tool", per_page=5), [{"tag_name": "v1"}])
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [1, 2])
        command = run.call_args.args[0]
        self.assertIn("--max-time", command)
        self.assertEqual(command[-1], "https://api.github.com/repos/example/tool/releases?per_page=5")

    @patch("lib.release_management.time.sleep")
    @patch("lib.release_management.run")
    def test_outage_is_bounded_and_diagnostics_exclude_raw_output(self, run, sleep):
        run.return_value = SimpleNamespace(returncode=6, stderr="private proxy", stdout="private body")
        with self.assertRaisesRegex(releases.GitHubReleaseUnavailable, "curl exit 6.*3 attempts") as error:
            releases.fetch_github_releases("example/tool")
        self.assertNotIn("private", str(error.exception))
        self.assertEqual(run.call_count, 3)
        self.assertEqual(sleep.call_count, 2)

    @patch("lib.release_management.run")
    def test_throttling_and_retry_after_do_not_prompt_immediate_retries(self, run):
        for headers, reason in (("403:0:1700000000:", "HTTP 403.*rate limit.*2023-11-14 22:13:20 UTC"),
                                ("429:::60", "HTTP 429.*Retry in 60 seconds"),
                                ("403:20::60", "HTTP 403.*rate limit"),
                                ("503:::120", "HTTP 503.*later retry")):
            with self.subTest(headers=headers):
                run.reset_mock()
                run.return_value = SimpleNamespace(returncode=22, stderr=headers, stdout="")
                with self.assertRaisesRegex(releases.GitHubReleaseUnavailable, reason):
                    releases.fetch_github_releases("example/tool")
                run.assert_called_once()

    @patch("lib.release_management.run")
    def test_permanent_and_malformed_responses_do_not_allow_installed_fallback(self, run):
        for code, status, body in ((22, "404:::", ""), (22, "403:10::", ""), (60, "000:::", ""),
                                   (0, "200:::", ""), (0, "200:::", "broken"), (0, "200:::", "[null]")):
            with self.subTest(code=code, status=status, body=body):
                run.reset_mock()
                run.return_value = SimpleNamespace(returncode=code, stderr=status, stdout=body)
                with self.assertRaises(RuntimeError) as error:
                    releases.fetch_github_releases("example/tool")
                self.assertNotIsInstance(error.exception, releases.GitHubReleaseUnavailable)
                run.assert_called_once()


class TestReleaseValidation(unittest.TestCase):
    def test_missing_state_is_fresh_but_invalid_state_is_retained(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root, 'release.json')
            def load():
                return load_json_state(str(path), read_error_label='release metadata',
                                       invalid_state_message='invalid release metadata')
            self.assertEqual(load(), {})
            for content in ('{broken', '[]', '{}', '\ufffd', ' ' * (1024 * 1024 + 1)):
                with self.subTest(content=content[:30]):
                    path.write_text(content)
                    with self.assertRaisesRegex(StateReadError, 'File retained'):
                        load()
                    self.assertEqual(path.read_text(), content)
            path.write_text('{"tag_name": "v1.0.0"}')
            self.assertEqual(load(), {'tag_name': 'v1.0.0'})

    def test_release_state_refuses_symlinks_and_special_files(self):
        with tempfile.TemporaryDirectory() as root:
            target = Path(root, 'target.json')
            target.write_text('{"tag_name": "v1.0.0"}')
            link, fifo = Path(root, 'link'), Path(root, 'fifo')
            link.symlink_to(target)
            os.mkfifo(fifo)
            for path in (link, fifo, Path(root)):
                with self.subTest(path=path), self.assertRaises(StateReadError):
                    load_json_state(str(path), read_error_label='metadata',
                                    invalid_state_message='invalid metadata')
            self.assertEqual(target.read_text(), '{"tag_name": "v1.0.0"}')

    def test_antistatic_invalid_metadata_does_not_replace_binary(self):
        from game import antistatic_steps

        cases = (
            ('ANTISTATIC_RELEASE_STATE_FILE', antistatic_steps._download_antistatic_binary,
             '_fetch_latest_antistatic_release'),
            ('ANTISTATIC_DB_RELEASE_STATE_FILE', antistatic_steps._download_antistatic_db_binary,
             '_fetch_latest_antistatic_db_release'),
        )
        with tempfile.TemporaryDirectory() as root:
            path = Path(root, 'release.json')
            for constant, install, fetch in cases:
                for state in ({'tag_name': ''}, {'other': 'value'}, {'tag_name': '../escape'},
                              {'tag_name': 'v0.10.0', 'sha256': 'invalid'}):
                    content = json.dumps(state)
                    path.write_text(content)
                    with (self.subTest(constant=constant, state=state),
                          patch.object(antistatic_steps, constant, str(path)),
                          patch.object(antistatic_steps, fetch, return_value=(
                              'v0.10.0', 'https://example.test/release', 'a' * 64)),
                          patch('lib.release_management.run') as download):
                        with self.assertRaises(StateReadError):
                            install('amd64')
                        download.assert_not_called()
                        self.assertEqual(path.read_text(), content)

    def test_download_failure_and_digest_mismatch_preserve_active_release(self):
        with tempfile.TemporaryDirectory() as root:
            binary, state = Path(root, 'example'), Path(root, 'release.json')
            binary.write_bytes(b'old')
            previous = json.dumps({'tag_name': 'v1', 'sha256': hashlib.sha256(b'old').hexdigest()})
            state.write_text(previous)
            for returncode in (0, 1):
                def download(command, **kwargs):
                    argv = shlex.split(command)
                    Path(argv[argv.index('-o') + 1]).write_bytes(b'unexpected')
                    return SimpleNamespace(returncode=returncode)
                with self.subTest(returncode=returncode), patch('lib.release_management.run', side_effect=download):
                    with self.assertRaisesRegex(RuntimeError, 'Failed to download|SHA-256 mismatch'):
                        install_binary_release(binary_name='example', binary_path=str(binary), state_path=str(state),
                                               tag_name='v2', download_url='https://example.test/v2', sha256='a' * 64)
                self.assertEqual(binary.read_bytes(), b'old')
                self.assertEqual(state.read_text(), previous)
                self.assertEqual(set(Path(root).iterdir()), {state, binary, Path(str(state) + '.operation.json.lock')})

    def test_interrupted_receipt_publication_reconciles_and_allows_previous_release(self):
        old, candidate = b"previous build", b"candidate build"
        old_hash, candidate_hash = (hashlib.sha256(blob).hexdigest() for blob in (old, candidate))
        for after_write in (False, True):
            with self.subTest(after_write=after_write), tempfile.TemporaryDirectory() as root:
                binary, state = Path(root, "example"), Path(root, "release.json")
                binary.write_bytes(old)
                releases.write_json_state(str(state), {"tag_name": "v1", "sha256": old_hash})
                write = releases.write_json_state

                def download(command, **kwargs):
                    argv = shlex.split(command)
                    Path(argv[argv.index("-o") + 1]).write_bytes(old if argv[-1].endswith("/v1") else candidate)
                    return SimpleNamespace(returncode=0)

                def fail(path, receipt):
                    if after_write:
                        write(path, receipt)
                    raise OSError(errno.ENOSPC, "fixture receipt failed")

                args = {"binary_name": "example", "binary_path": str(binary), "state_path": str(state)}
                with patch.object(releases, "run", side_effect=download), \
                        patch.object(releases, "write_json_state", side_effect=fail), self.assertRaises(OSError):
                    install_binary_release(**args, tag_name="v2", download_url="https://example.test/v2", sha256=candidate_hash)
                self.assertEqual(binary.read_bytes(), candidate)
                backup, = Path(root).glob(".basaltwater-release-*/previous")
                self.assertEqual(backup.read_bytes(), old)

                with patch.object(releases, "run", side_effect=download):
                    self.assertEqual(install_binary_release(**args, tag_name="v1", download_url="https://example.test/v1",
                                                           sha256=old_hash), "v1")
                self.assertEqual(binary.read_bytes(), old)
                self.assertEqual(json.loads(state.read_bytes()), {"tag_name": "v1", "sha256": old_hash})
                self.assertFalse(Path(str(state) + ".operation.json").exists())
                self.assertEqual(list(Path(root).glob(".basaltwater-release-*")), [])

    def test_same_tag_rejects_changed_local_or_publisher_bytes(self):
        with tempfile.TemporaryDirectory() as root, patch('lib.release_management.run') as download:
            binary, state = Path(root, 'example'), Path(root, 'release.json')
            trusted = hashlib.sha256(b'original').hexdigest()
            receipt = json.dumps({'tag_name': 'v1', 'sha256': trusted})
            state.write_text(receipt)
            binary.write_bytes(b'changed')
            for digest, error in ((trusted, 'SHA-256 mismatch'), ('b' * 64, 'Publisher SHA-256 changed')):
                with self.subTest(digest=digest), self.assertRaisesRegex(RuntimeError, error):
                    install_binary_release(binary_name='example', binary_path=str(binary), state_path=str(state),
                                           tag_name='v1', download_url='https://example.test/v1', sha256=digest)
                self.assertEqual(state.read_text(), receipt)
                self.assertEqual(binary.read_bytes(), b'changed')
            download.assert_not_called()

    @patch("lib.release_management.fetch_github_releases")
    def test_latest_verified_asset_skips_prereleases_and_requires_digest(self, mock_fetch):
        mock_fetch.return_value = [
            {
                "tag_name": "4.8-beta1",
                "prerelease": True,
                "assets": [],
            },
            {
                "tag_name": "4.7.2-stable",
                "prerelease": False,
                "assets": [
                    {
                        "name": "Godot_v4.7.2-stable_linux.x86_64.zip",
                        "browser_download_url": "https://example.test/godot.zip",
                        "digest": f"sha256:{'a' * 64}",
                    }
                ],
            },
        ]

        self.assertEqual(
            fetch_latest_verified_github_release_asset(
                "godotengine/godot",
                asset_matches=lambda _tag, name: name.endswith("linux.x86_64.zip"),
                missing_asset_description="missing Godot asset",
            ),
            ("4.7.2-stable", "https://example.test/godot.zip", "a" * 64),
        )

    def test_release_tag_is_safe_as_path_component(self):
        self.assertEqual(validate_release_tag("v1.2.3-rc.1"), "v1.2.3-rc.1")
        for invalid in ("../../etc", "release/name", "v1\nnext", "", "."):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                validate_release_tag(invalid)

    def test_release_download_requires_credential_free_https(self):
        self.assertEqual(
            validate_release_download_url("https://example.test/release"),
            "https://example.test/release",
        )
        for invalid in (
            "http://example.test/release",
            "https://token@example.test/release",
            "file:///tmp/release",
            "",
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                validate_release_download_url(invalid)

    def test_release_sha256_digest_is_strict_and_normalized(self):
        self.assertEqual(
            validate_release_sha256_digest(f"sha256:{'A' * 64}"),
            "a" * 64,
        )
        for invalid in ("a" * 64, "sha512:" + "a" * 64, "sha256:bad", ""):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                validate_release_sha256_digest(invalid)

    @patch("lib.release_management.run")
    def test_binary_name_cannot_escape_private_download_directory(self, mock_run):
        with self.assertRaisesRegex(ValueError, "Invalid release binary name"):
            install_binary_release(
                binary_name="../escape",
                binary_path="/usr/local/bin/example",
                tag_name="v1.0.0",
                download_url="https://example.test/release",
                sha256="a" * 64,
                state_path="/tmp/unused",
            )

        mock_run.assert_not_called()


if __name__ == "__main__":
    unittest.main()

"""Security tests for shared release installation helpers."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import errno
import io
import json
import os
import shlex
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import remote_setup
from common import godot_steps
from lib import release_management as releases, setup_common, setup_payloads, setup_releases
from lib.config import SetupConfig
from lib.release_management import (
    fetch_latest_verified_github_release_asset,
    install_binary_release,
    load_json_state,
    validate_release_download_url,
    validate_release_sha256_digest,
    validate_release_tag,
)
from lib.state_read import StateReadError
from web import github_runner_steps


class TestControllerReleasePages(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.build = self.root / "build"
        self.build.mkdir()
        self.payload = self.build / setup_payloads.RELEASE_PAGES
        self.enterContext(patch.object(Path, "home", return_value=self.root))
        self.enterContext(patch("lib.concurrency._lock_root", return_value=str(self.root)))
        self.enterContext(patch.object(setup_payloads, "PAYLOAD_ROOT", str(self.root / "leases")))
        self.which = self.enterContext(patch.object(setup_releases.shutil, "which", return_value="/usr/bin/gh"))
        self.gh = self.enterContext(patch.object(setup_releases, "run_captured"))
        self.gh.return_value = self.response()
        self.config = SetupConfig(host="vm.example.test", username="publisher", system_type="server_lite",
                                  publishing_tools=["butler"])

    def response(self, repo="itchio/butler", tag="v1", name="butler-linux-amd64.zip", digest="a" * 64):
        release = dict(tag_name=tag, draft=False, prerelease=False, published_at="2026-01-01T00:00:00Z",
                       body="private notes", assets=[dict(name=name, digest="sha256:" + digest, uploader="private user",
                         browser_download_url=f"https://github.com/{repo}/releases/download/{tag}/{name}")])
        body = json.dumps([release | dict(draft=True, tag_name="private-draft"),
                           release | dict(prerelease=True, tag_name="preview"), release])
        return subprocess.CompletedProcess([], 0, 'HTTP/2.0 200 OK\r\nETag: W/"abc"\r\n\r\n' + body, "private")

    def test_cache_shares_one_request_and_revalidates_with_nonzero_gh_304(self):
        with patch.dict(os.environ, GH_TOKEN="private-token", GH_DEBUG="api"):
            setup_releases.stage_release_pages(self.config, self.build)
        command = self.gh.call_args.args[0]
        self.assertEqual(command, ["/usr/bin/gh", "api", "--hostname", "github.com", "--include",
                                   "repos/itchio/butler/releases?per_page=20"])
        self.assertEqual(self.gh.call_args.kwargs["env"]["GH_DEBUG"], "")
        self.assertEqual(self.gh.call_args.kwargs["env"]["GH_PROMPT_DISABLED"], "1")
        self.assertFalse(self.gh.call_args.kwargs["capture_stderr"])
        initial = self.payload.read_bytes()
        self.assertNotIn(b"private", initial)
        self.assertNotIn(b"preview", initial)
        self.assertNotIn(b"abc", initial)
        cache, = self.root.glob(".cache/**/*.json")
        self.assertEqual(cache.stat().st_mode & 0o777, 0o600)
        self.assertNotIn(b"private", cache.read_bytes())
        for index in range(9):
            self.config.host = f"host-{index}.example.test"
            self.payload.unlink()
            setup_releases.stage_release_pages(self.config, self.build)
            self.assertEqual(self.payload.read_bytes(), initial)
        self.gh.assert_called_once()
        self.gh.return_value = subprocess.CompletedProcess([], 1, "HTTP/2.0 304 Not Modified\n\n", "")
        saved = json.loads(cache.read_text())
        saved["checked"] -= setup_releases._TTL
        cache.write_text(json.dumps(saved))
        self.payload.unlink()
        setup_releases.stage_release_pages(self.config, self.build)
        self.assertEqual(self.gh.call_args.args[0][-2:], ["--header", 'If-None-Match: W/"abc"'])
        self.assertGreater(json.loads(cache.read_text())["checked"], saved["checked"])
        self.assertEqual(self.payload.read_bytes(), initial)
        self.config.deploy_latest = True
        self.gh.return_value = self.response(tag="v2")
        setup_releases.stage_release_pages(self.config, self.build)
        self.assertEqual(self.gh.call_count, 3)
        self.assertEqual(json.loads(self.payload.read_bytes())["itchio/butler"][0]["tag_name"], "v2")

    def test_ssh_payload_feeds_real_target_selectors_and_expires(self):
        self.config.enable_github_runner = True
        self.gh.side_effect = [self.response("actions/runner", "v2.340.0", "actions-runner-linux-x64-2.340.0.tar.gz"),
                               self.response()]
        setup_releases.stage_release_pages(self.config, self.build)
        setup_common._write_remote_args_file(str(self.build), ["--dry-run"])
        with tarfile.open(fileobj=io.BytesIO(setup_common.create_tar_from_dir(str(self.build), exclude_payloads=True))) as tar:
            self.assertNotIn("./" + setup_payloads.RELEASE_PAGES, tar.getnames())
        archive = setup_common._create_payload_archive(str(self.build))
        runtime = self.root / "runtime"
        runtime.mkdir()

        def apply(argv):
            self.assertEqual(argv, ["--dry-run"])
            self.assertEqual(github_runner_steps._latest_runner_release()[0], "2.340.0")
            self.assertEqual(godot_steps.fetch_latest_butler_release("amd64")[0], "v1")
            return 0

        with patch.object(releases, "run", return_value=SimpleNamespace(returncode=0, stderr="", stdout="[]")) as curl:
            with setup_payloads.payload_workspace(60) as lease:
                setup_payloads.receive_payloads(io.BytesIO(archive), lease)
                with (setup_payloads.link_payloads(lease, str(runtime)),
                      patch.object(sys, "argv", ["setup", "--args-file", str(Path(lease, setup_common.REMOTE_ARGS_FILENAME))]),
                      patch.object(remote_setup, "_run_setup_args", side_effect=apply)):
                    self.assertFalse(os.path.lexists(runtime / setup_payloads.RELEASE_PAGES))
                    self.assertEqual(remote_setup._run_main(), 0)
                    curl.assert_not_called()
            self.assertFalse(Path(lease).exists())
            self.assertEqual(releases.fetch_github_releases("actions/runner"), [])
            curl.assert_called_once()

    def test_concurrent_setups_share_a_single_locked_refresh(self):
        builds = [self.root / f"vm-{index}" for index in range(4)]
        for build in builds:
            build.mkdir()
        with ThreadPoolExecutor(max_workers=len(builds)) as executor:
            tasks = [executor.submit(setup_releases.stage_release_pages, self.config, build) for build in builds]
            for task in tasks:
                task.result()
        self.gh.assert_called_once()
        self.assertEqual(len({(build / setup_payloads.RELEASE_PAGES).read_bytes() for build in builds}), 1)

    def test_controller_throttle_stops_uncached_requests_but_keeps_fresh_pages(self):
        setup_releases.stage_release_pages(self.config, self.build)
        initial = self.payload.read_bytes()
        self.payload.unlink()
        self.config.enable_github_runner = True
        self.config.install_godot = True
        self.gh.reset_mock()
        self.gh.return_value = subprocess.CompletedProcess(
            [], 1, 'HTTP/2.0 403 Forbidden\r\nRetry-After: 120\r\n\r\nprivate response', "")
        with patch("sys.stdout", new_callable=io.StringIO) as output:
            setup_releases.stage_release_pages(self.config, self.build)
        self.gh.assert_called_once()
        self.assertIn("Retry in 120 seconds", output.getvalue())
        self.assertNotIn("private response", output.getvalue())
        self.assertEqual(self.payload.read_bytes(), initial)

    def test_unsafe_cache_tree_cannot_supply_metadata_or_receive_writes(self):
        unrelated = self.root / "other"
        unrelated.mkdir()
        (self.root / ".cache").symlink_to(unrelated)
        setup_releases.stage_release_pages(self.config, self.build)
        self.gh.assert_called_once()
        self.assertTrue(self.payload.is_file())
        self.assertEqual(list(unrelated.iterdir()), [])

    def test_unsafe_cache_entry_does_not_supply_an_etag_or_release(self):
        setup_releases.stage_release_pages(self.config, self.build)
        self.payload.unlink()
        cache, = self.root.glob(".cache/**/*.json")
        cache.chmod(0o666)
        self.gh.return_value = self.response(tag="v2")
        setup_releases.stage_release_pages(self.config, self.build)
        self.assertNotIn("--header", self.gh.call_args.args[0])
        self.assertEqual(json.loads(self.payload.read_bytes())["itchio/butler"][0]["tag_name"], "v2")

    def test_disabled_missing_and_unavailable_gh_do_not_require_credentials_or_replay_stale_data(self):
        self.config.dry_run = True
        setup_releases.stage_release_pages(self.config, self.build)
        self.config.dry_run = False
        self.config.publishing_tools = ["steamcmd"]
        setup_releases.stage_release_pages(self.config, self.build)
        self.which.assert_not_called()
        self.config.publishing_tools = ["butler"]
        self.which.return_value = None
        setup_releases.stage_release_pages(self.config, self.build)
        self.gh.assert_not_called()
        self.which.return_value = "/usr/bin/gh"
        setup_releases.stage_release_pages(self.config, self.build)
        self.payload.unlink()
        self.config.deploy_latest = True
        for failure in (subprocess.TimeoutExpired(["gh"], 20), OSError("private"),
                        subprocess.CompletedProcess([], 1, "HTTP/2.0 401 Unauthorized\n\nprivate", "private"),
                        subprocess.CompletedProcess([], 0, "HTTP/2.0 200 OK\n\n[null]", "")):
            with self.subTest(failure=failure), patch("sys.stdout", new_callable=io.StringIO) as output:
                self.gh.side_effect = [failure]
                setup_releases.stage_release_pages(self.config, self.build)
                self.assertFalse(self.payload.exists())
                self.assertNotIn("private", output.getvalue())

    def test_cache_rejects_wrong_repo_and_unexpected_asset_origin(self):
        setup_releases.stage_release_pages(self.config, self.build)
        self.payload.unlink()
        cache, = self.root.glob(".cache/**/*.json")
        saved = json.loads(cache.read_bytes())
        cache.write_text(json.dumps(saved | {"repo": "example/other"}))
        self.gh.return_value = self.response("example/other")
        setup_releases.stage_release_pages(self.config, self.build)
        self.assertNotIn("--header", self.gh.call_args.args[0])
        self.assertFalse(self.payload.exists())

    def test_local_payload_preserves_digest_checks_and_only_serves_the_matching_page(self):
        self.gh.return_value = self.response(digest="bad")
        setup_releases.stage_release_pages(self.config, self.build)
        with setup_payloads.payload_workspace(60) as lease:
            setup_payloads.move_payloads(str(self.build), lease)
            pages = setup_releases.load_release_pages(str(Path(lease, setup_common.REMOTE_ARGS_FILENAME)))
            with (releases.setup_release_pages(pages),
                  patch.object(releases, "run", return_value=SimpleNamespace(returncode=0, stderr="", stdout="[]")) as curl):
                with self.assertRaisesRegex(RuntimeError, "Invalid release asset metadata"):
                    godot_steps.fetch_latest_butler_release("amd64")
                curl.assert_not_called()
                self.assertEqual(releases.fetch_github_releases("itchio/butler", per_page=10), [])
                self.assertEqual(releases.fetch_github_releases("actions/runner"), [])
                self.assertEqual(curl.call_count, 2)


class TestGitHubReleaseLookup(unittest.TestCase):
    def test_authenticated_first_uses_private_header_only_until_request_finishes(self):
        from lib.github_api import GitHubCredential

        secret = "fictional-release-token"
        files = []

        def request(command, **kwargs):
            self.assertEqual(command[-1], "https://api.github.com/repos/example/tool/releases?per_page=20")
            self.assertNotIn(secret, repr((command, kwargs)))
            if not files:
                path = Path(command[command.index("-H") + 1][1:])
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                self.assertEqual(path.read_text(), f"Authorization: Bearer {secret}\n")
                files.append(path)
                return SimpleNamespace(returncode=22, stderr="401:::", stdout="")
            self.assertFalse(files[0].exists())
            self.assertNotIn("-H", command)
            return SimpleNamespace(returncode=0, stderr="200:12::", stdout="[]")

        with (patch("lib.github_api.resolve_github_credential", return_value=GitHubCredential("GH_TOKEN", secret)),
              patch.object(releases, "run", side_effect=request) as run):
            self.assertEqual(releases.fetch_github_releases("example/tool"), [])
        self.assertEqual(run.call_count, 2)

    @patch("lib.release_management.time.time", return_value=1700000000)
    @patch("lib.release_management.run")
    def test_secondary_limit_without_retry_headers_pauses_other_lookups_in_this_run(self, run, now):
        run.return_value = SimpleNamespace(returncode=22, stderr="403:12::",
            stdout='{"message":"You have exceeded a secondary rate limit. Private details."}')
        with releases.setup_release_pages({"example/cached": [{"tag_name": "v1"}]}):
            with self.assertRaisesRegex(releases.GitHubRateLimit, "Retry in 60 seconds") as failure:
                releases.fetch_github_releases("example/one")
            self.assertNotIn("Private", str(failure.exception))
            self.assertIn("--fail-with-body", run.call_args.args[0])
            self.assertEqual(releases.fetch_github_releases("example/cached")[0]["tag_name"], "v1")
            with self.assertRaises(releases.GitHubRateLimit):
                releases.fetch_github_releases("example/two")
            run.assert_called_once()
            now.return_value += 61
            run.return_value = SimpleNamespace(returncode=0, stderr="200:10::", stdout="[]")
            for _ in range(3):
                self.assertEqual(releases.fetch_github_releases("example/two"), [])
            self.assertEqual(run.call_count, 2)
        self.assertEqual(releases.fetch_github_releases("example/two"), [])
        self.assertEqual(run.call_count, 3)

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

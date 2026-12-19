"""Tests for lib/deploy_utils.py: deployment parsing, type detection, and redeploy logic."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from lib.deploy_utils import (
    parse_deploy_spec,
    create_safe_directory_name,
    detect_project_type,
    get_project_root,
    is_ruby_project,
    get_deployment_metadata_path,
    save_deployment_metadata,
    load_deployment_metadata,
    should_redeploy,
    extract_repo_name,
    parse_repository_source,
    public_udp_enabled,
    repository_stage_name,
)
from lib.command_display import redacted_git_url
from lib.setup_common import _checkout_repository_ref, _refresh_repository_cache, clone_repository
from lib.state_read import StateReadError
from lib.validation import validate_deploy_git_url


class TestRepositorySelection(unittest.TestCase):
    url = "https://git.example.net/example/server.git"

    def test_branch_tag_and_default_are_distinct_sources(self):
        sources = [self.url, self.url + "#branch=release/stable", self.url + "#tag=v0.9.3"]
        self.assertEqual(len({repository_stage_name(source) for source in sources}), 3)
        for source, ref in zip(sources, (None, "refs/heads/release/stable", "refs/tags/v0.9.3")):
            with self.subTest(source=source):
                validate_deploy_git_url(source)
                self.assertEqual(parse_repository_source(source), (self.url, ref))
                self.assertEqual(extract_repo_name(source), "server")
                self.assertEqual(redacted_git_url(source), source)

    def test_public_udp_opt_out_keeps_the_ref_and_is_a_distinct_source(self):
        for plain, opted_out, ref in (
            (self.url, self.url + "#public-udp=off", None),
            (self.url + "#branch=main", self.url + "#branch=main&public-udp=off", "refs/heads/main"),
            (self.url + "#tag=v1", self.url + "#tag=v1&public-udp=off", "refs/tags/v1"),
        ):
            with self.subTest(source=opted_out):
                validate_deploy_git_url(opted_out)
                self.assertEqual(parse_repository_source(opted_out), (self.url, ref))
                self.assertEqual(redacted_git_url(opted_out), opted_out)
                self.assertTrue(public_udp_enabled(plain))
                self.assertFalse(public_udp_enabled(opted_out))
                self.assertNotEqual(repository_stage_name(plain), repository_stage_name(opted_out))

    def test_unsafe_selectors_and_credentials_are_rejected(self):
        for suffix in ("#token=secret", "#branch=", "#branch=-option", "#branch=../main",
                       "#branch=main:other", "#branch=a//b", "#tag=a.lock/b", "#tag=a/.hidden",
                       "#branch=main?secret", "#branch=a\\b", "#tag=v1#token=secret", "?token=secret#branch=main",
                       "#public-udp=on", "#branch=main&public-udp=on", "#public-udp=off&branch=main",
                       "#&public-udp=off", "#branch=main&token=secret",
                       "#branch=main&public-udp=off&public-udp=off"):
            with self.subTest(suffix=suffix), self.assertRaises(ValueError):
                validate_deploy_git_url(self.url + suffix)
        credential_url = "https://token@github.com/example/server.git#branch=main"
        with self.assertRaises(ValueError):
            validate_deploy_git_url(credential_url)
        self.assertEqual(redacted_git_url(credential_url), "https://REPLACE_WITH_GIT_URL")

    @patch("lib.setup_common.subprocess.run")
    def test_selected_ref_fetches_explicit_namespace_before_reset(self, run):
        run.return_value = MagicMock(returncode=0, stderr="")
        with tempfile.TemporaryDirectory() as directory:
            self.assertTrue(_checkout_repository_ref(directory, "refs/heads/release/stable", self.url))
        commands = [call.args[0] for call in run.call_args_list]
        self.assertEqual(commands[0][1:5], ["-c", "maintenance.autoDetach=false", "-c", "gc.autoDetach=false"])
        self.assertEqual(commands[0][-1], "+refs/heads/release/stable:refs/basaltwater/deploy")
        self.assertEqual(commands[1][-3:], ["reset", "--hard", "refs/basaltwater/deploy"])
        self.assertEqual(commands[2][-2:], ["clean", "-fdx"])

    @patch("lib.setup_common.subprocess.run")
    def test_missing_selected_ref_does_not_use_stale_checkout(self, run):
        run.return_value = MagicMock(returncode=128, stderr="missing remote ref")
        with tempfile.TemporaryDirectory() as directory:
            self.assertFalse(_refresh_repository_cache(self.url + "#branch=missing", directory, "server"))
        run.assert_called_once()
        self.assertEqual(run.call_args.args[0][-1], "+refs/heads/missing:refs/basaltwater/deploy")

    @patch("lib.setup_common.subprocess.run")
    def test_new_cache_clones_base_url_then_selects_ref(self, run):
        run.return_value = MagicMock(returncode=0, stderr="")
        with tempfile.TemporaryDirectory() as directory:
            cache = os.path.join(directory, "cache")
            self.assertTrue(_refresh_repository_cache(self.url + "#tag=v0.9.3", cache, "server"))
        commands = [call.args[0] for call in run.call_args_list]
        self.assertEqual(commands[0], ["git", "clone", "--no-checkout", "--", self.url, cache])
        self.assertEqual(commands[1][-1], "+refs/tags/v0.9.3:refs/basaltwater/deploy")

    @patch("lib.deploy_utils.get_git_commit_hash", return_value="selected-commit")
    @patch("lib.setup_common._refresh_repository_cache")
    @patch("lib.setup_common.subprocess.run")
    def test_dry_run_fetches_selected_branch_without_touching_cache(self, run, refresh, _commit):
        run.return_value = MagicMock(returncode=0, stderr="")
        with tempfile.TemporaryDirectory() as directory:
            result = clone_repository(self.url + "#branch=release/stable", directory,
                                      cache_dir=os.path.join(directory, "cache"), dry_run=True)
        self.assertEqual(result[1], "selected-commit")
        refresh.assert_not_called()
        commands = [call.args[0] for call in run.call_args_list]
        self.assertIn("--no-checkout", commands[0])
        self.assertEqual(commands[0][-2], self.url)
        self.assertIn("--depth", commands[1])
        self.assertEqual(commands[1][-1], "+refs/heads/release/stable:refs/basaltwater/deploy")

    def test_github_setup_clone_and_ref_fetch_use_the_scoped_credential(self):
        from lib.github_api import GitHubCredential

        url = "https://github.com/example/server.git"
        credential = GitHubCredential("GH_TOKEN", "fictional-deploy-token")
        network_steps = []
        files = []

        def git(command, **kwargs):
            if "ls-remote" in command:
                self.assertIn("--get-url", command)
                return subprocess.CompletedProcess(command, 0, url + "\n", "")
            if "clone" in command or "fetch" in command:
                network_steps.append("clone" if "clone" in command else "fetch")
                include = next(argument for argument in command if argument.startswith("include.path="))
                path = Path(include.split("=", 1)[1])
                files.append(path)
                self.assertIn(f'[http "{url}"]', path.read_text())
                self.assertIn(credential.basic(), path.read_text())
                self.assertNotIn(credential.basic(), repr((command, kwargs)))
                self.assertIn(f"http.{url}.followRedirects=false", command)
            else:
                self.assertFalse(any("include.path=" in argument for argument in command))
            return subprocess.CompletedProcess(command, 0, "", "")

        with (tempfile.TemporaryDirectory() as directory,
              patch("lib.github_api.resolve_github_credential", return_value=credential),
              patch("lib.setup_common.subprocess.run", side_effect=git),
              patch("lib.deploy_utils.get_git_commit_hash", return_value="selected-commit")):
            self.assertEqual(clone_repository(url + "#branch=main", directory)[1], "selected-commit")
        self.assertEqual(network_steps, ["clone", "fetch"])
        self.assertTrue(all(not path.exists() for path in files))

    def test_cached_staging_failures_do_not_return_a_checkout(self):
        for results in (
            [MagicMock(returncode=128, stderr="transfer failed")],
            [MagicMock(returncode=0), MagicMock(returncode=128, stderr="origin failed")],
            [subprocess.TimeoutExpired("git", 300)],
        ):
            with self.subTest(results=results), tempfile.TemporaryDirectory() as directory, \
                 patch("lib.setup_common.resource_lock"), \
                 patch("lib.setup_common._refresh_repository_cache", return_value=True), \
                 patch("lib.setup_common.subprocess.run", side_effect=results), \
                 patch("lib.deploy_utils.get_git_commit_hash") as commit:
                self.assertIsNone(clone_repository(self.url, directory, cache_dir=os.path.join(directory, "cache")))
                commit.assert_not_called()

    @patch("lib.setup_common.subprocess.run")
    def test_missing_remote_head_never_falls_back_to_a_stale_branch(self, run):
        run.side_effect = [MagicMock(returncode=0), MagicMock(returncode=1, stderr="missing remote HEAD")]
        with tempfile.TemporaryDirectory() as directory:
            self.assertFalse(_refresh_repository_cache(self.url, directory, "server"))
        commands = [call.args[0] for call in run.call_args_list]
        self.assertEqual(len(commands), 2)
        self.assertEqual(commands[-1], ["git", "-C", directory, "remote", "set-head", "origin", "--auto"])

    def test_successful_clone_without_a_head_commit_is_refused(self):
        for dry_run, cached in ((False, False), (False, True), (True, True)):
            with self.subTest(dry_run=dry_run, cached=cached), tempfile.TemporaryDirectory() as directory, \
                 patch("lib.setup_common.resource_lock"), \
                 patch("lib.setup_common._refresh_repository_cache", return_value=True), \
                 patch("lib.setup_common.subprocess.run", return_value=MagicMock(returncode=0)), \
                 patch("lib.deploy_utils.get_git_commit_hash", return_value=None) as commit:
                self.assertIsNone(clone_repository(self.url, directory,
                                                   cache_dir=os.path.join(directory, "cache") if cached else None,
                                                   dry_run=dry_run))
                commit.assert_called_once()


class TestParseDeploySpec(unittest.TestCase):
    def test_local_path(self):
        domain, path = parse_deploy_spec('/var/www')
        self.assertIsNone(domain)
        self.assertEqual(path, '/var/www')

    def test_domain_with_path(self):
        domain, path = parse_deploy_spec('example.com/blog')
        self.assertEqual(domain, 'example.com')
        self.assertEqual(path, '/blog')

    def test_domain_only(self):
        domain, path = parse_deploy_spec('example.com')
        self.assertEqual(domain, 'example.com')
        self.assertEqual(path, '/')

    def test_domain_with_nested_path(self):
        domain, path = parse_deploy_spec('example.com/app/v2')
        self.assertEqual(domain, 'example.com')
        self.assertEqual(path, '/app/v2')


class TestCreateSafeDirectoryName(unittest.TestCase):
    def test_domain_only(self):
        name = create_safe_directory_name('example.com', '/')
        self.assertEqual(name, 'example_com')

    def test_domain_with_path(self):
        name = create_safe_directory_name('example.com', '/blog')
        self.assertEqual(name, 'example_com__blog')

    def test_local_path_root(self):
        name = create_safe_directory_name(None, '/')
        self.assertEqual(name, 'root')

    def test_local_path_subdir(self):
        name = create_safe_directory_name(None, '/var/www')
        self.assertEqual(name, 'var_www')

    def test_no_dots_in_domain(self):
        name = create_safe_directory_name('localhost', '/')
        self.assertEqual(name, 'localhost')


class TestDetectProjectType(unittest.TestCase):
    def test_ruby_markers_are_unsupported_not_a_project_type(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            with open(os.path.join(tmpdir, '.ruby-version'), 'w') as f:
                f.write('3.2.0')
            self.assertTrue(is_ruby_project(tmpdir))
            self.assertEqual(detect_project_type(tmpdir), 'unknown')

    def test_gemfile_is_detected_by_unsupported_guard(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            with open(os.path.join(tmpdir, 'Gemfile'), 'w') as f:
                f.write("gem 'rails'\n")
            self.assertTrue(is_ruby_project(tmpdir))
            self.assertEqual(detect_project_type(tmpdir), 'unknown')

    def test_config_ru_is_detected_by_unsupported_guard(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            with open(os.path.join(tmpdir, 'config.ru'), 'w') as f:
                f.write('run Rails.application')
            self.assertTrue(is_ruby_project(tmpdir))
            self.assertEqual(detect_project_type(tmpdir), 'unknown')

    def test_node_project(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            with open(os.path.join(tmpdir, 'package.json'), 'w') as f:
                f.write('{}')
            self.assertEqual(detect_project_type(tmpdir), 'node')

    def test_static_project(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            with open(os.path.join(tmpdir, 'index.html'), 'w') as f:
                f.write('<html></html>')
            self.assertEqual(detect_project_type(tmpdir), 'static')

    def test_unknown_project(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            self.assertEqual(detect_project_type(tmpdir), 'unknown')

    def test_public_directory_is_static_fallback(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            os.makedirs(os.path.join(tmpdir, 'public'))
            self.assertEqual(detect_project_type(tmpdir), 'unknown')


class TestGetProjectRoot(unittest.TestCase):
    def test_node_with_dist(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            dist_dir = os.path.join(tmpdir, 'dist')
            os.makedirs(dist_dir)
            self.assertEqual(get_project_root(tmpdir, 'node'), dist_dir)

    def test_node_with_build(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            build_dir = os.path.join(tmpdir, 'build')
            os.makedirs(build_dir)
            self.assertEqual(get_project_root(tmpdir, 'node'), build_dir)

    def test_static_fallback(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            self.assertEqual(get_project_root(tmpdir, 'static'), tmpdir)

class TestDeploymentMetadata(unittest.TestCase):
    def test_save_and_load(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            save_deployment_metadata(tmpdir, 'https://git.example.com/repo.git', 'abc123')
            metadata = load_deployment_metadata(tmpdir)
            self.assertIsNotNone(metadata)
            self.assertEqual(metadata['git_url'], 'https://git.example.com/repo.git')
            self.assertEqual(metadata['commit_hash'], 'abc123')

    def test_invalid_metadata_blocks_incremental_redeploy_and_preserves_file(self):
        with tempfile.TemporaryDirectory() as directory:
            path = get_deployment_metadata_path(directory)
            for content in ('invalid', 'null', '[]', '{}', '{"git_url":1,"commit_hash":"abc"}', '{"git_url":"url","commit_hash":[]}'):
                with self.subTest(content=content):
                    with open(path, 'w') as stream:
                        stream.write(content)
                    with self.assertRaises(StateReadError):
                        should_redeploy(directory, 'url', 'hash', full_deploy=False)
                    with open(path) as stream:
                        self.assertEqual(stream.read(), content)

    def test_metadata_links_and_special_files_are_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            path = get_deployment_metadata_path(directory)
            original = os.path.join(directory, 'original.json')
            with open(original, 'w') as stream:
                stream.write('{"git_url":"url","commit_hash":"hash"}')
            os.symlink(original, path)
            with self.assertRaises(StateReadError):
                load_deployment_metadata(directory)
            os.unlink(path)
            os.mkfifo(path)
            with self.assertRaises(StateReadError):
                load_deployment_metadata(directory)

    def test_null_commit_metadata_is_supported(self):
        with tempfile.TemporaryDirectory() as directory:
            save_deployment_metadata(directory, 'url', None)
            self.assertEqual(load_deployment_metadata(directory)['commit_hash'], None)


class TestShouldRedeploy(unittest.TestCase):
    def test_full_deploy_always_true(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            self.assertTrue(should_redeploy(tmpdir, 'url', 'hash', full_deploy=True))

    def test_no_existing_deployment(self):
        self.assertTrue(should_redeploy('/nonexistent/path', 'url', 'hash', full_deploy=False))

    def test_no_commit_hash(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            self.assertTrue(should_redeploy(tmpdir, 'url', None, full_deploy=False))

    def test_no_metadata(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            self.assertTrue(should_redeploy(tmpdir, 'url', 'hash', full_deploy=False))

    def test_same_commit_skip(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            save_deployment_metadata(tmpdir, 'url', 'hash123')
            self.assertFalse(should_redeploy(tmpdir, 'url', 'hash123', full_deploy=False))

    def test_different_commit_redeploy(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            save_deployment_metadata(tmpdir, 'url', 'old_hash')
            self.assertTrue(should_redeploy(tmpdir, 'url', 'new_hash', full_deploy=False))

    def test_different_git_url_redeploy(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            save_deployment_metadata(tmpdir, 'old_url', 'hash')
            self.assertTrue(should_redeploy(tmpdir, 'new_url', 'hash', full_deploy=False))


if __name__ == '__main__':
    unittest.main()

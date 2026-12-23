"""Multiple personal repositories share one VM while retaining registrations."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shlex
import stat
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from common.service_tools import web_panel_github_runner as panel
from lib.arg_parser import create_setup_argument_parser
from lib.config import SetupConfig
from lib import github_runner_credentials as credentials
from lib.github_runner_config import PROFILE, repository_instance
from lib.release_management import GitHubReleaseUnavailable
from lib.setup_report import SetupReport
from tests import test_github_runner as fixtures
from web import github_runner_steps as steps


def multiple(**overrides) -> SetupConfig:
    return fixtures.config(ci_repository="", ci_repositories=["owner/first", "owner/second"], **overrides)


class MultipleConfigurationTests(unittest.TestCase):
    def test_queue_preparation_uses_shared_coordinator(self) -> None:
        with patch("lib.builds.coordinator.ensure_coordinator") as ensure:
            steps._prepare_queue()
        ensure.assert_called_once_with()

    def test_instance_scope_mismatch_and_disabled_runner_fail_before_filesystem_access(self) -> None:
        for instance, policy in ((repository_instance("owner/second"), fixtures.policy()),
                                 ("", fixtures.policy() | {"enabled": False})):
            with (patch.object(fixtures.gate, "read_json_file", return_value=policy),
                  patch.object(fixtures.gate.os, "lstat") as inspect,
                  self.assertRaises(ValueError)):
                fixtures.gate.check_installation(instance=instance)
            inspect.assert_not_called()

    def test_repeated_repository_flags_survive_saved_and_remote_round_trips(self) -> None:
        parser = create_setup_argument_parser("test")
        parsed = parser.parse_args(["localhost", "operator", "--ci-repository", "owner/first",
                                    "--ci-repository", "owner/second", "--ci-allowed-user", "alice"])
        original = SetupConfig.from_args(parsed, PROFILE)
        remote_parser = create_setup_argument_parser("remote", for_remote=True)
        remote_args = remote_parser.parse_args(shlex.split(" ".join(original.to_remote_args())))
        remote_args.host = "localhost"
        for restored in (SetupConfig.from_args(remote_args, PROFILE),
                         SetupConfig.from_dict("localhost", PROFILE, original.to_dict())):
            self.assertEqual(restored.ci_repositories, ["owner/first", "owner/second"])
        self.assertEqual(" ".join(original.to_setup_command()).count("--ci-repository"), 2)

    def test_invalid_repositories_and_ambiguous_token_file_are_rejected(self) -> None:
        for fields in (dict(ci_repository="owner/first"), dict(ci_organization="owner"),
                       dict(ci_repositories=["owner/first", "OWNER/FIRST"]), dict(ci_repositories=["../bad"]),
                       dict(ci_repositories="owner/first"), dict(ci_repositories=[f"owner/repo{i}" for i in range(21)]),
                       dict(ci_registration_token_file="/private/token")):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                fixtures.config(**(dict(ci_repository="", ci_repositories=["owner/first", "owner/second"]) | fields))

    def test_gh_permission_failure_for_one_repository_still_stages_other_tokens(self) -> None:
        with (tempfile.TemporaryDirectory() as temporary,
              patch.object(credentials, "_token_from_gh", side_effect=[ValueError("denied"), b"B" * 40]) as gh):
            target = Path(temporary, "payload")
            self.assertTrue(credentials.prepare_registration_payload(multiple(ci_register_with_gh=True), str(target)))
            self.assertEqual([call.args[0].ci_repository for call in gh.call_args_list], ["owner/first", "owner/second"])
            self.assertEqual(json.loads((target / "tokens.json").read_text()), {"owner/second": "B" * 40})
            self.assertEqual(stat.S_IMODE((target / "tokens.json").stat().st_mode), 0o600)

    def test_single_saved_repository_list_requests_matching_scope_and_single_token(self) -> None:
        saved = fixtures.config(ci_repository="", ci_repositories=["owner/first"]).to_dict()
        configured = SetupConfig.from_dict("localhost", PROFILE, saved)
        configured.ci_register_with_gh = True
        with (tempfile.TemporaryDirectory() as temporary,
              patch.object(credentials.shutil, "which", return_value="/usr/bin/gh"),
              patch.object(credentials.subprocess, "run", return_value=subprocess.CompletedProcess(
                  [], 0, b"A" * 40)) as run):
            target = Path(temporary, "payload")
            self.assertTrue(credentials.prepare_registration_payload(configured, str(target)))
            self.assertIn("repos/owner/first/actions/runners/registration-token", run.call_args.args[0])
            self.assertEqual((target / "token").read_bytes(), b"A" * 40)
            self.assertFalse((target / "tokens.json").exists())
            self.assertEqual(configured.ci_repositories, ["owner/first"])
            self.assertEqual(configured.ci_repository, "")


class MultipleInstallationTests(unittest.TestCase):
    def setUp(self) -> None:
        fixtures.InstallationTests.setUp(self)
        self.units.side_effect = None

        def register(application, policy, token, account, paths=None):
            for name in steps.CREDENTIAL_FILES:
                (application / name).write_text("generated:" + policy["repository"])

        self.register.side_effect = register

    def paths(self, repository: str):
        return steps._paths(repository_instance(repository))

    def test_outage_preserves_each_supported_release_and_applies_allowlist(self) -> None:
        steps.setup_github_runner(multiple())
        secondary = Path(self.paths("owner/second").policy)
        secondary.write_text(json.dumps(json.loads(secondary.read_text()) | {"runner_version": "2.340.1"}))
        self.latest.side_effect = GitHubReleaseUnavailable("HTTP 429")
        report = SetupReport()
        with (report.capture(), patch.object(steps, "_download_release") as download,
              patch.object(fixtures.gate, "check_installation") as check):
            steps.setup_github_runner(multiple(ci_allowed_users=["bob"]))
        download.assert_not_called()
        self.assertEqual(report.notes[0].severity, "warning")
        self.assertIn("HTTP 429", report.notes[0].message)
        for path, version, instance in ((Path(steps.POLICY), fixtures.VERSION, ""),
                                        (secondary, "2.340.1", repository_instance("owner/second"))):
            check.assert_any_call(require_registration=False, instance=instance)
            saved = json.loads(path.read_text())
            self.assertEqual(saved["runner_version"], version)
            self.assertEqual(saved["allowed_users"], ["bob"])
            self.assertEqual(saved["registration"], "pending")
        with self.assertRaises(GitHubReleaseUnavailable):
            steps.update_github_runners()

    def test_older_release_page_keeps_newer_runner_while_updating_an_older_peer(self) -> None:
        steps.setup_github_runner(multiple())
        primary = Path(steps.POLICY)
        secondary = Path(self.paths("owner/second").policy)
        for path, version in ((primary, "2.338.0"), (secondary, "2.340.1")):
            path.write_text(json.dumps(json.loads(path.read_text()) | {"runner_version": version}))
        listener = Path(self.paths("owner/second").app, "bin/Runner.Listener")
        listener.write_bytes(b"newer")
        with (patch.object(steps, "_download_release", wraps=steps._download_release) as download,
              patch.object(fixtures.gate, "check_installation") as check):
            steps.setup_github_runner(multiple(ci_allowed_users=["bob"]))
        download.assert_called_once()
        check.assert_any_call(require_registration=False, instance=repository_instance("owner/second"))
        self.assertEqual(json.loads(primary.read_text())["runner_version"], fixtures.VERSION)
        self.assertEqual(json.loads(secondary.read_text())["runner_version"], "2.340.1")
        self.assertEqual(json.loads(secondary.read_text())["allowed_users"], ["bob"])
        self.assertEqual(listener.read_bytes(), b"newer")

    def test_outage_blocks_new_or_outdated_instances_before_mutating_services(self) -> None:
        self.latest.side_effect = GitHubReleaseUnavailable("HTTP 429")
        with self.assertRaises(GitHubReleaseUnavailable):
            steps.setup_github_runner(multiple())
        self.run.assert_not_called()
        self.latest.side_effect = None
        steps.setup_github_runner(multiple())
        self.latest.side_effect = GitHubReleaseUnavailable("HTTP 429")
        self.run.reset_mock()
        secondary = Path(self.paths("owner/second").policy)
        secondary.write_text(json.dumps(json.loads(secondary.read_text()) | {"runner_version": "2.338.0"}))
        with self.assertRaisesRegex(ValueError, "supported minimum"):
            steps.setup_github_runner(multiple())
        secondary.unlink()
        with self.assertRaises(GitHubReleaseUnavailable):
            steps.setup_github_runner(multiple())
        self.run.assert_not_called()

    def test_broken_installation_or_invalid_upstream_metadata_still_blocks_rerun(self) -> None:
        steps.setup_github_runner(multiple())
        self.run.reset_mock()
        self.latest.side_effect = GitHubReleaseUnavailable("HTTP 429")
        with (patch.object(fixtures.gate, "check_installation", side_effect=ValueError("unsafe installation")),
              self.assertRaisesRegex(ValueError, "unsafe installation")):
            steps.setup_github_runner(multiple())
        self.latest.side_effect = RuntimeError("Invalid release asset metadata")
        with self.assertRaisesRegex(RuntimeError, "Invalid release asset metadata"):
            steps.setup_github_runner(multiple())
        self.run.assert_not_called()

    def test_private_setup_umask_keeps_both_release_trees_traversable(self) -> None:
        previous = os.umask(0o077)
        try:
            steps.setup_github_runner(multiple())
        finally:
            os.umask(previous)
        for paths in (steps._paths(), self.paths("owner/second")):
            # The fixture's tarball contains executables without a bin directory entry.
            for path in (Path(paths.app), Path(paths.app, "bin"), Path(paths.app, "bin/Runner.Listener")):
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o755, path)
            self.assertEqual(stat.S_IMODE(Path(paths.home).stat().st_mode), 0o700)

    def test_registers_multiple_repositories_and_preserves_ids_when_reordered(self) -> None:
        bundle = self.token.with_name("tokens.json")
        bundle.write_text(json.dumps({"owner/first": "A" * 40, "owner/second": "B" * 40}))
        bundle.chmod(0o600)
        with patch.object(steps, "_download_release", wraps=steps._download_release) as download:
            steps.setup_github_runner(multiple(ci_registration_payload=True))
        download.assert_called_once()
        self.assertEqual(sum(call.args[0] == ["apt-get", *steps.APT_LOCK_OPTIONS, *steps.APT_UPDATE_OPTIONS, "update"]
                             for call in self.run.call_args_list), 1)
        self.assertFalse(bundle.exists())
        secondary = self.paths("owner/second")
        self.assertEqual(json.loads(Path(secondary.policy).read_text())["registration"], "registered")
        self.assertEqual(Path(secondary.app, ".credentials").read_text(), "generated:owner/second")
        self.assertEqual(self.register.call_count, 2)
        steps.setup_github_runner(fixtures.config(ci_repository="", ci_repositories=["owner/second", "owner/first"]))
        self.assertEqual(self.register.call_count, 2)
        self.assertEqual(json.loads(Path(steps.POLICY).read_text())["repository"], "owner/first")

    def test_registration_failure_does_not_block_other_repositories_or_future_retry(self) -> None:
        bundle = self.token.with_name("tokens.json")
        bundle.write_text(json.dumps({"owner/first": "A" * 40, "owner/second": "B" * 40}))
        bundle.chmod(0o600)
        register = self.register.side_effect

        def fail_first(application, policy, token, account, paths=None):
            if policy["repository"] == "owner/first":
                raise RuntimeError("rejected")
            register(application, policy, token, account, paths)

        self.register.side_effect = fail_first
        steps.setup_github_runner(multiple(ci_registration_payload=True))
        self.assertEqual(json.loads(Path(steps.POLICY).read_text())["registration"], "pending")
        self.assertEqual(json.loads(Path(self.paths("owner/second").policy).read_text())["registration"], "registered")

    def test_removing_primary_retains_secondary_registration_without_creating_duplicate(self) -> None:
        steps.setup_github_runner(multiple())
        secondary = self.paths("owner/second")
        steps.setup_github_runner(fixtures.config(ci_repository="owner/second"))
        self.assertFalse(json.loads(Path(steps.POLICY).read_text())["enabled"])
        self.assertTrue(json.loads(Path(secondary.policy).read_text()).get("enabled", True))
        self.assertIn(unittest.mock.call(["systemctl", "disable", "--now", steps.SERVICE], timeout=120), self.run.call_args_list)
        steps.setup_github_runner(multiple())
        self.assertTrue(json.loads(Path(steps.POLICY).read_text()).get("enabled", True))

    def test_removed_secondary_is_disabled_and_can_be_readded(self) -> None:
        steps.setup_github_runner(multiple())
        secondary = self.paths("owner/second")
        steps.setup_github_runner(fixtures.config(ci_repository="owner/first"))
        self.assertFalse(json.loads(Path(secondary.policy).read_text())["enabled"])
        steps.setup_github_runner(multiple())
        self.assertTrue(json.loads(Path(secondary.policy).read_text()).get("enabled", True))

    def test_release_upgrades_share_one_download_and_preserve_all_registrations(self) -> None:
        bundle = self.token.with_name("tokens.json")
        bundle.write_text(json.dumps({"owner/first": "A" * 40, "owner/second": "B" * 40}))
        bundle.chmod(0o600)
        steps.setup_github_runner(multiple(ci_registration_payload=True))
        secondary = self.paths("owner/second")
        for paths in (steps._paths(), secondary):
            saved = json.loads(Path(paths.policy).read_text()) | {"runner_version": "2.338.0"}
            Path(paths.policy).write_text(json.dumps(saved))
            Path(paths.app, "bin/Runner.Listener").write_bytes(b"old")
        with patch.object(steps, "_download_release", wraps=steps._download_release) as download:
            steps.setup_github_runner(multiple())
        download.assert_called_once()
        self.assertEqual(self.register.call_count, 2)
        for paths, repository in ((steps._paths(), "owner/first"), (secondary, "owner/second")):
            self.assertEqual(json.loads(Path(paths.policy).read_text())["runner_version"], fixtures.VERSION)
            self.assertEqual(Path(paths.app, ".credentials").read_text(), "generated:" + repository)
            self.assertEqual(Path(paths.app, "bin/Runner.Listener").read_bytes(), b"code")

    def test_panel_registers_next_pending_repository_using_only_installed_policy(self) -> None:
        steps.setup_github_runner(multiple())
        primary = json.loads(Path(steps.POLICY).read_text()) | {"registration": "registered"}
        secondary = self.paths("owner/second")
        pending = json.loads(Path(secondary.policy).read_text())
        with patch.object(fixtures.gate, "check_installation", side_effect=[primary, pending]) as check:
            steps.register_pending_runner(b"B" * 40)
        self.assertEqual(check.call_args.kwargs["instance"], secondary.instance)
        self.assertEqual(json.loads(Path(secondary.policy).read_text())["registration"], "registered")


class MultiplePanelTests(unittest.TestCase):
    def test_lists_all_repositories_and_registers_one_pending_scope_at_a_time(self) -> None:
        snapshot = panel.RunnerSnapshot(policy=fixtures.policy() | {"registration": "registered"})
        snapshot.instances = [panel.RunnerSnapshot(policy=fixtures.policy() | {"repository": name, "registration": "pending"})
                              for name in ("owner/first", "owner/second")]
        with patch.object(panel, "collect_runner_status", return_value=snapshot):
            page = panel.render_runner_page(True, "", "host", navigation=(), csrf="csrf", secure=True)
            snapshot.instances[0].policy["registration"] = "registered"
            refreshed = panel.render_runner_page(True, "", "host", navigation=(), csrf="csrf", secure=True)
        for name in ("owner/repo", "owner/first", "owner/second"):
            self.assertIn(name, page)
        for document, pending in ((page, "first"), (refreshed, "second")):
            with self.subTest(pending=pending):
                self.assertEqual(document.count('name="token"'), 1)
                self.assertEqual(document.count("/settings/actions/runners/new"), 1)
                self.assertIn(f'href="https://github.com/owner/{pending}/settings/actions/runners/new"', document)

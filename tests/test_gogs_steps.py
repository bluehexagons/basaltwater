"""Tests for web.gogs_steps."""

from __future__ import annotations

import argparse
import json
import os
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, mock_open, patch
from urllib.parse import parse_qs

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import common.common_steps as common_steps
from lib.config import SetupConfig
from lib.arg_parser import add_setup_arguments
from lib.gogs_config import parse_gogs_spec
from web import gogs_steps, service_storage


class TestParseGogsSpec(unittest.TestCase):
    def test_domain_defaults_port(self):
        domain, port = parse_gogs_spec("git.example.com")
        self.assertEqual((domain, port), ("git.example.com", 3000))

    def test_domain_and_port(self):
        domain, port = parse_gogs_spec("git.example.com:8080", strict=True)
        self.assertEqual((domain, port), ("git.example.com", 8080))

    def test_hostless_port(self):
        domain, port = parse_gogs_spec("8080", strict=True)
        self.assertEqual((domain, port), ("", 8080))

    def test_invalid_port_rejected_in_strict_mode(self):
        with self.assertRaisesRegex(ValueError, "Invalid Gogs port: nope"):
            parse_gogs_spec("git.example.com:nope", strict=True)

    def test_ssl_uses_dedicated_loopback_backend_port(self):
        config = SetupConfig(
            host="192.168.0.51",
            username="admin",
            system_type="server_web",
            gogs=[":3000"],
            enable_ssl=True,
        )

        self.assertEqual(gogs_steps.gogs_backend_port(config, 3000), 13000)

    def test_ssl_backend_avoids_same_public_port(self):
        config = SetupConfig(
            host="192.168.0.51",
            username="admin",
            system_type="server_web",
            gogs=[":13000"],
            enable_ssl=True,
        )

        self.assertEqual(gogs_steps.gogs_backend_port(config, 13000), 13001)

    def test_parser_and_config_preserve_repeatable_sources(self):
        parser = argparse.ArgumentParser()
        add_setup_arguments(parser, for_remote=True, include_host=False)
        args = parser.parse_args(
            [
                "--gogs",
                ":3000",
                "/srv/gogs",
                "--gogs-source",
                "192.168.0.0/24",
                "--gogs-source",
                "10.0.0.5",
            ]
        )
        args.host = "10.0.0.41"
        args.username = "admin"
        config = SetupConfig.from_args(args, "server_web")

        self.assertEqual(config.gogs_sources, ["192.168.0.0/24", "10.0.0.5"])
        self.assertIn("--gogs-source 192.168.0.0/24", config.to_remote_args())
        self.assertIn("--gogs-source 10.0.0.5", config.to_setup_command())


class TestRemoteGogsIdentity(unittest.TestCase):
    def test_remote_setup_and_refresh_retain_client_address(self):
        from remote_setup import config_from_remote_args

        controller = SetupConfig(
            host="10.100.0.100", username="agent", system_type="server_web",
            gogs=[":3000", "/srv/gogs"], enable_ssl=True,
            gogs_sources=["192.168.0.45/32"],
        )
        parser = argparse.ArgumentParser()
        add_setup_arguments(parser, for_remote=True, include_host=False)
        with patch("remote_setup.resolve_machine_type", return_value="vm"):
            remote = config_from_remote_args(
                parser.parse_args(shlex.split(" ".join(controller.to_remote_args())))
            )
        self.assertEqual(remote.host, "localhost")
        self.assertEqual(remote.target_host, controller.host)

        saved = SetupConfig.from_dict("localhost", "server_web", remote.to_dict())
        with patch("remote_setup.resolve_machine_type", return_value="vm"):
            refreshed = config_from_remote_args(
                parser.parse_args(shlex.split(" ".join(saved.to_remote_args())))
            )
        for config in (remote, refreshed):
            with patch("web.gogs_steps._load_or_create_gogs_secret_key", return_value="secret"):
                content = gogs_steps.generate_gogs_app_ini(
                    config, git_home="/home/git", data_path="/srv/gogs",
                    domain="", port=3000, backend_port=13000,
                )
            self.assertIn("EXTERNAL_URL = https://10.100.0.100:3000/", content)
            self.assertIn("SSH_DOMAIN = 10.100.0.100", content)
            with (
                patch("web.gogs_steps.generate_self_signed_cert") as certificate,
                patch("web.gogs_steps._remove_stale_gogs_nginx_sites"),
                patch("web.gogs_steps.configure_nginx_auth_failure_ban"),
                patch("web.gogs_steps.os.path.exists", return_value=True),
                patch("builtins.open", mock_open()) as writer,
                patch("web.gogs_steps.run", return_value=SimpleNamespace(returncode=0)) as runner,
            ):
                gogs_steps._write_gogs_nginx_config(config, "", 3000, 13000)
                gogs_steps._wait_for_gogs_frontend(config, "", 3000)
            certificate.assert_called_once_with("10.100.0.100", [])
            self.assertIn("server_name 10.100.0.100;", writer().write.call_args.args[0])
            self.assertIn("10.100.0.100:3000:127.0.0.1", runner.call_args.args[0])

    def test_named_and_tunnel_modes_preserve_address_rules(self):
        config = SetupConfig(
            host="localhost", target_host="10.100.0.100", username="agent",
            system_type="server_web", gogs=[":3000"], enable_ssl=True,
        )
        self.assertEqual(gogs_steps._gogs_public_host(config, "git.example.test"), "git.example.test")
        self.assertEqual(gogs_steps._gogs_external_url(config, "", 3000), "https://127.0.0.1:3000/")
        self.assertEqual(gogs_steps._gogs_public_host(config, ""), "10.100.0.100")

    def test_current_target_replaces_saved_address(self):
        config = SetupConfig(
            host="10.100.0.101", target_host="10.100.0.100", username="agent",
            system_type="server_web", gogs=[":3000"],
        )
        self.assertIn("--target-host 10.100.0.101", config.to_remote_args())

    def test_invalid_target_address_is_rejected(self):
        for host in ("", "10.0.0.1/24", "bad host", "host;id", 123):
            with self.subTest(host=host), self.assertRaisesRegex(ValueError, "Invalid target host"):
                SetupConfig(host="localhost", username="agent", system_type="server_web", target_host=host)


class TestFetchPreferredGogsRelease(unittest.TestCase):
    @patch("lib.release_management.run")
    def test_unknown_release_architecture_is_rejected(self, mock_run):
        mock_run.return_value = SimpleNamespace(returncode=0, stdout="riscv64\n", stderr="")
        with self.assertRaisesRegex(RuntimeError, "Unsupported release architecture: riscv64"):
            gogs_steps.detect_release_arch()

    @patch("lib.release_management.run")
    def test_prefers_aged_release_when_available(self, mock_run):
        # Dates are relative to now so the test stays stable over time: the
        # newest release is within the 7-day min-age window (too fresh) and
        # the older one is well past it (aged, hence preferred).
        now = datetime.now(timezone.utc)
        fresh = (now - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        aged = (now - timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
        payload = [
            {
                "tag_name": "v2.0.0",
                "published_at": fresh,
                "draft": False,
                "prerelease": False,
                "assets": [
                    {
                        "name": "gogs_v2.0.0_linux_amd64.tar.gz",
                        "browser_download_url": "https://example.com/v2.0.0.tgz",
                        "digest": f"sha256:{'b' * 64}",
                    }
                ],
            },
            {
                "tag_name": "v1.9.0",
                "published_at": aged,
                "draft": False,
                "prerelease": False,
                "assets": [
                    {
                        "name": "gogs_v1.9.0_linux_amd64.tar.gz",
                        "browser_download_url": "https://example.com/v1.9.0.tgz",
                        "digest": f"sha256:{'a' * 64}",
                    }
                ],
            },
        ]
        mock_run.return_value = SimpleNamespace(returncode=0, stdout=json.dumps(payload), stderr="")

        with patch.dict(os.environ, {"BASALTWATER_DEPENDENCY_MIN_AGE_DAYS": "7"}):
            tag_name, download_url, digest = gogs_steps.fetch_preferred_gogs_release("amd64")

        self.assertEqual(tag_name, "v1.9.0")
        self.assertEqual(download_url, "https://example.com/v1.9.0.tgz")
        self.assertEqual(digest, "a" * 64)

    @patch("lib.release_management.run")
    def test_release_without_publisher_digest_is_rejected(self, mock_run):
        payload = [
            {
                "tag_name": "v1.9.0",
                "published_at": "2020-01-01T00:00:00Z",
                "draft": False,
                "prerelease": False,
                "assets": [
                    {
                        "name": "gogs_v1.9.0_linux_amd64.tar.gz",
                        "browser_download_url": "https://example.com/v1.9.0.tgz",
                    }
                ],
            }
        ]
        mock_run.return_value = SimpleNamespace(
            returncode=0, stdout=json.dumps(payload), stderr=""
        )

        with self.assertRaisesRegex(RuntimeError, "publisher-provided SHA-256"):
            gogs_steps.fetch_preferred_gogs_release("amd64")


class TestInstallGogsRelease(unittest.TestCase):
    def test_update_keeps_newer_installed_release_when_older_is_preferred(self):
        with tempfile.TemporaryDirectory() as directory:
            releases = Path(directory) / "releases"
            current = Path(directory) / "current"
            installed = releases / f"v0.14.10-{'b' * 12}"
            installed.mkdir(parents=True)
            (installed / "gogs").touch()
            current.symlink_to(installed)
            with (
                patch.object(gogs_steps, "GOGS_RELEASES_DIR", str(releases)),
                patch.object(gogs_steps, "GOGS_CURRENT_DIR", str(current)),
                patch.object(gogs_steps, "detect_release_arch", return_value="amd64"),
                patch.object(gogs_steps, "fetch_preferred_gogs_release", return_value=(
                    "v0.14.9", "https://example.test/gogs.tar.gz", "a" * 64,
                )),
                patch.object(gogs_steps, "_load_gogs_state", return_value={
                    "tag_name": "v0.14.10", "archive_sha256": "b" * 64,
                }),
                patch.object(gogs_steps, "run") as run,
            ):
                self.assertEqual(gogs_steps.install_or_update_gogs_release(),
                                 ("v0.14.10", False, "b" * 64))
                (installed / "gogs").unlink()
                with self.assertRaisesRegex(RuntimeError, "newer Gogs release disagrees"):
                    gogs_steps.install_or_update_gogs_release()
            run.assert_not_called()

    def test_interrupted_publication_restores_links_and_preserves_cancellation(self):
        for interruption_type in (KeyboardInterrupt, SystemExit):
            for existing in (False, True):
                for interrupted_link in ("current", "binary"):
                    with (
                        self.subTest(
                            interruption=interruption_type,
                            existing=existing,
                            link=interrupted_link,
                        ),
                        tempfile.TemporaryDirectory() as directory,
                    ):
                        current = os.path.join(directory, "current")
                        binary = os.path.join(directory, "binary")
                        previous = {current: "old-release", binary: "old-binary"}
                        if existing:
                            for path, target in previous.items():
                                os.symlink(target, path)
                        interruption = interruption_type()
                        interrupted_path = os.path.join(directory, interrupted_link)
                        interrupted = False

                        def run(command, **kwargs):
                            nonlocal interrupted
                            self.assertTrue(kwargs["check"])
                            tokens = shlex.split(command)
                            destination = tokens[-1]
                            if os.path.lexists(destination):
                                os.unlink(destination)
                            if tokens[:2] == ["ln", "-sfn"]:
                                os.symlink(tokens[-2], destination)
                                if not interrupted and destination == interrupted_path:
                                    interrupted = True
                                    raise interruption
                            elif tokens[:2] != ["rm", "-f"]:
                                self.fail(f"Unexpected host command: {command}")

                        with (
                            patch.object(gogs_steps, "GOGS_CURRENT_DIR", current),
                            patch.object(gogs_steps, "GOGS_BINARY_LINK", binary),
                            patch.object(gogs_steps, "run", side_effect=run),
                        ):
                            with self.assertRaises(interruption_type) as error:
                                gogs_steps._publish_gogs_release(os.path.join(directory, "release"))
                        self.assertIs(error.exception, interruption)
                        for path, target in previous.items():
                            if existing:
                                self.assertEqual(os.readlink(path), target)
                            else:
                                self.assertFalse(os.path.lexists(path))

    def test_recovery_continues_after_interruption_and_reports_evidence(self):
        for publication_type, recovery_type in (
            (RuntimeError, KeyboardInterrupt),
            (RuntimeError, SystemExit),
            (KeyboardInterrupt, RuntimeError),
            (SystemExit, KeyboardInterrupt),
        ):
            with (
                self.subTest(publication=publication_type, recovery=recovery_type),
                tempfile.TemporaryDirectory() as directory,
            ):
                current = os.path.join(directory, "current")
                binary = os.path.join(directory, "binary")
                os.symlink("old-release", current)
                os.symlink("old-binary", binary)
                publication_error = publication_type("publication interrupted")
                recovery_error = recovery_type()
                publication_failed = False
                attempted = []

                def run(command, **kwargs):
                    nonlocal publication_failed
                    self.assertTrue(kwargs["check"])
                    tokens = shlex.split(command)
                    self.assertEqual(tokens[:2], ["ln", "-sfn"])
                    destination = tokens[-1]
                    attempted.append(destination)
                    if publication_failed and destination == binary:
                        raise recovery_error
                    os.unlink(destination)
                    os.symlink(tokens[-2], destination)
                    if destination == binary:
                        publication_failed = True
                        raise publication_error

                expected = (
                    publication_error
                    if not isinstance(publication_error, Exception)
                    else recovery_error
                )
                with (
                    patch.object(gogs_steps, "GOGS_CURRENT_DIR", current),
                    patch.object(gogs_steps, "GOGS_BINARY_LINK", binary),
                    patch.object(gogs_steps, "run", side_effect=run),
                ):
                    with self.assertRaises(type(expected)) as error:
                        gogs_steps._publish_gogs_release(os.path.join(directory, "release"))
                self.assertIs(error.exception, expected)
                self.assertEqual(attempted, [current, binary, binary, current])
                self.assertEqual(os.readlink(current), "old-release")
                self.assertEqual(os.readlink(binary), current + "/gogs")
                evidence = "\n".join(error.exception.__notes__)
                for detail in (
                    "publication interrupted", publication_type.__name__,
                    recovery_type.__name__, binary, "old-binary",
                ):
                    self.assertIn(detail, evidence)
                if expected is recovery_error:
                    self.assertIs(error.exception.__cause__, publication_error)

    def test_failed_first_publication_removes_only_new_links(self):
        with tempfile.TemporaryDirectory() as directory:
            current = os.path.join(directory, "current")
            binary = os.path.join(directory, "binary")

            def run(command, **kwargs):
                tokens = shlex.split(command)
                if tokens[:2] == ["ln", "-sfn"]:
                    os.symlink(tokens[-2], tokens[-1])
                    if tokens[-1] == binary:
                        raise RuntimeError("publication denied")
                elif tokens[:2] == ["rm", "-f"]:
                    os.unlink(tokens[-1])
                else:
                    self.fail(f"Unexpected host command: {command}")

            with (
                patch.object(gogs_steps, "GOGS_CURRENT_DIR", current),
                patch.object(gogs_steps, "GOGS_BINARY_LINK", binary),
                patch.object(gogs_steps, "run", side_effect=run),
            ):
                with self.assertRaisesRegex(RuntimeError, "publication denied"):
                    gogs_steps._publish_gogs_release(os.path.join(directory, "release"))
            self.assertFalse(os.path.lexists(current))
            self.assertFalse(os.path.lexists(binary))

    def test_failed_publication_restores_selection_and_allows_retry(self):
        for failed_link in ("current", "binary"):
            for restore_fails in (False, True):
                with self.subTest(failed_link=failed_link, restore_fails=restore_fails), tempfile.TemporaryDirectory() as directory:
                    releases = os.path.join(directory, "releases")
                    previous = os.path.join(releases, "v1.2.3-" + "b" * 12)
                    target = os.path.join(releases, "v1.2.4-" + "a" * 12)
                    current = os.path.join(directory, "current")
                    binary = os.path.join(directory, "binary")
                    for release in (previous, target):
                        os.makedirs(release)
                        open(os.path.join(release, "gogs"), "w").close()
                    os.symlink(previous, current)
                    os.symlink(current + "/gogs", binary)
                    fail_path = current if failed_link == "current" else binary
                    publication_failed = False

                    def run(command, **kwargs):
                        nonlocal publication_failed
                        tokens = shlex.split(command)
                        if tokens[:2] == ["ln", "-sfn"]:
                            destination = tokens[-1]
                            if not publication_failed and destination == fail_path:
                                publication_failed = True
                                # Model a command that unlinks the old entry before failing.
                                os.unlink(destination)
                                raise RuntimeError("publication denied")
                            if publication_failed and restore_fails and destination == current:
                                raise RuntimeError("recovery denied")
                            if os.path.lexists(destination):
                                os.unlink(destination)
                            os.symlink(tokens[-2], destination)
                        stdout = f"{'a' * 64} archive" if tokens[0] == "sha256sum" else ""
                        return SimpleNamespace(returncode=0, stdout=stdout, stderr="")

                    with (
                        patch.object(gogs_steps, "GOGS_RELEASES_DIR", releases),
                        patch.object(gogs_steps, "GOGS_CURRENT_DIR", current),
                        patch.object(gogs_steps, "GOGS_BINARY_LINK", binary),
                        patch.object(gogs_steps, "detect_release_arch", return_value="amd64"),
                        patch.object(gogs_steps, "fetch_preferred_gogs_release", return_value=("v1.2.4", "https://example.com/gogs.tar.gz", "a" * 64)),
                        patch.object(gogs_steps, "_load_gogs_state", return_value={"tag_name": "v1.2.3", "archive_sha256": "b" * 64}),
                        patch.object(gogs_steps, "run", side_effect=run),
                    ):
                        with self.assertRaisesRegex(RuntimeError, "publication denied") as error:
                            gogs_steps.install_or_update_gogs_release()
                        if restore_fails:
                            self.assertIn("recovery denied", str(error.exception))
                            self.assertIn(current, str(error.exception))
                            continue
                        self.assertEqual(os.path.realpath(current), previous)
                        self.assertEqual(os.readlink(binary), current + "/gogs")
                        # Saved metadata still describes the old selection; a retry must work.
                        self.assertEqual(gogs_steps.install_or_update_gogs_release(), ("v1.2.4", True, "a" * 64))
                        self.assertEqual(os.path.realpath(current), target)

    @patch("web.gogs_steps.run")
    @patch("web.gogs_steps.os.path.exists", return_value=True)
    @patch(
        "web.gogs_steps.os.path.realpath",
        return_value=f"/opt/gogs/releases/v1.2.4-{'a' * 12}",
    )
    @patch(
        "web.gogs_steps._load_gogs_state",
        return_value={"tag_name": "v1.2.4", "archive_sha256": "a" * 64},
    )
    @patch(
        "web.gogs_steps.fetch_preferred_gogs_release",
        return_value=("v1.2.4", "https://example.com/gogs-v1.2.4.tar.gz", "a" * 64),
    )
    @patch("web.gogs_steps.detect_release_arch", return_value="amd64")
    def test_skips_only_when_installed_digest_matches(
        self,
        _arch,
        _fetch,
        _state,
        _realpath,
        _exists,
        mock_run,
    ):
        self.assertEqual(
            gogs_steps.install_or_update_gogs_release(),
            ("v1.2.4", False, "a" * 64),
        )
        mock_run.assert_not_called()

    @patch("web.gogs_steps.run")
    @patch("web.gogs_steps.os.path.exists", return_value=True)
    @patch(
        "web.gogs_steps.os.path.realpath",
        return_value=f"/opt/gogs/releases/v1.2.4-{'a' * 12}",
    )
    @patch(
        "web.gogs_steps._load_gogs_state",
        return_value={"tag_name": "v1.2.4", "archive_sha256": "b" * 64},
    )
    @patch(
        "web.gogs_steps.fetch_preferred_gogs_release",
        return_value=("v1.2.4", "https://example.com/gogs-v1.2.4.tar.gz", "a" * 64),
    )
    @patch("web.gogs_steps.detect_release_arch", return_value="amd64")
    def test_refuses_to_delete_active_release_when_state_digest_disagrees(
        self,
        _arch,
        _fetch,
        _state,
        _realpath,
        _exists,
        mock_run,
    ):
        with self.assertRaisesRegex(RuntimeError, "Refusing to replace the active"):
            gogs_steps.install_or_update_gogs_release()

        mock_run.assert_not_called()

    @patch("web.gogs_steps.run")
    @patch(
        "web.gogs_steps.fetch_preferred_gogs_release",
        return_value=("../../escape", "https://example.com/gogs.tar.gz", "a" * 64),
    )
    @patch("web.gogs_steps.detect_release_arch", return_value="amd64")
    def test_rejects_release_tag_path_traversal(self, _arch, _fetch, mock_run):
        with self.assertRaisesRegex(ValueError, "Invalid release tag"):
            gogs_steps.install_or_update_gogs_release()

        mock_run.assert_not_called()

    @patch("web.gogs_steps.run")
    @patch("web.gogs_steps.os.path.lexists", return_value=False)
    @patch("web.gogs_steps.os.path.exists", return_value=False)
    @patch("web.gogs_steps._load_gogs_state", return_value={"tag_name": "v1.2.3", "archive_sha256": "b" * 64})
    @patch(
        "web.gogs_steps.fetch_preferred_gogs_release",
        return_value=("v1.2.4", "https://example.com/gogs-v1.2.4.tar.gz", "a" * 64),
    )
    @patch("web.gogs_steps.detect_release_arch", return_value="amd64")
    def test_validates_extracted_binary_before_activating_release(
        self,
        _arch,
        _fetch,
        mock_state,
        _exists,
        _lexists,
        mock_run,
    ):
        def result_for(command: str, **_kwargs):
            stdout = f"{'a' * 64}  archive\n" if command.startswith("sha256sum ") else "v1.2.4"
            return SimpleNamespace(returncode=0, stdout=stdout, stderr="")

        mock_run.side_effect = result_for

        tag_name, changed, digest = gogs_steps.install_or_update_gogs_release()

        mock_state.assert_called_once_with()
        self.assertEqual((tag_name, changed), ("v1.2.4", True))
        self.assertEqual(digest, "a" * 64)
        calls = mock_run.call_args_list
        version_index = next(
            index for index, call in enumerate(calls) if call.args[0].endswith("/gogs --version")
        )
        activate_index = next(
            index
            for index, call in enumerate(calls)
            if call.args[0].startswith(
                f"ln -sfn /opt/gogs/releases/v1.2.4-{'a' * 12} /opt/gogs/current"
            )
        )
        self.assertLess(version_index, activate_index)
        self.assertTrue(calls[version_index].kwargs["check"])
        self.assertTrue(calls[version_index].kwargs["capture_output"])
        self.assertEqual(
            calls[version_index].kwargs["cwd"],
            f"/opt/gogs/releases/v1.2.4-{'a' * 12}",
        )
        download_command = next(
            call.args[0]
            for call in calls
            if call.args[0].startswith("curl -fL ")
        )
        self.assertIn("/basaltwater-gogs-release-", download_command)
        self.assertNotIn("-o /tmp/gogs_", download_command)
        self.assertIn("--proto-redir '=https'", download_command)
        checksum_index = next(
            index for index, call in enumerate(calls) if call.args[0].startswith("sha256sum ")
        )
        extract_index = next(
            index for index, call in enumerate(calls) if call.args[0].startswith("tar -xzf ")
        )
        self.assertLess(checksum_index, extract_index)

    @patch("web.gogs_steps.run")
    @patch("web.gogs_steps.os.path.exists", return_value=False)
    @patch("web.gogs_steps._load_gogs_state", return_value={"tag_name": "v1.2.3", "archive_sha256": "b" * 64})
    @patch(
        "web.gogs_steps.fetch_preferred_gogs_release",
        return_value=("v1.2.4", "https://example.com/gogs-v1.2.4.tar.gz", "a" * 64),
    )
    @patch("web.gogs_steps.detect_release_arch", return_value="amd64")
    def test_checksum_failure_stops_before_extraction_or_activation(
        self,
        _arch,
        _fetch,
        mock_state,
        _exists,
        mock_run,
    ):
        def result_for(command: str, **_kwargs):
            stdout = f"{'b' * 64}  archive\n" if command.startswith("sha256sum ") else ""
            return SimpleNamespace(returncode=0, stdout=stdout, stderr="")

        mock_run.side_effect = result_for

        with self.assertRaisesRegex(RuntimeError, "checksum"):
            gogs_steps.install_or_update_gogs_release()

        mock_state.assert_called_once_with()
        commands = [call.args[0] for call in mock_run.call_args_list]
        self.assertFalse(any(command.startswith("tar -xzf ") for command in commands))
        self.assertFalse(any("/opt/gogs/current" in command for command in commands))


class TestGenerateGogsConfig(unittest.TestCase):
    def test_data_directory_setup_prepares_all_writable_runtime_paths(self):
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(gogs_steps, "_gogs_identity", return_value=SimpleNamespace(pw_uid=os.getuid(), pw_gid=os.getgid())):
            data = Path(directory) / "gogs"
            config_path = gogs_steps._ensure_gogs_data_dirs(str(data), directory, "/home/git")
            self.assertEqual(config_path, str(data / "custom/conf/app.ini"))
            for path in ("data/tmp/uploads", "data/attachments", "data/avatars", "data/repo-avatars", "data/sessions"):
                self.assertTrue((data / path).is_dir())

    def test_data_directory_setup_rejects_symlinked_subpath(self):
        with tempfile.TemporaryDirectory() as directory:
            outside = os.path.join(directory, "outside")
            os.mkdir(outside)
            os.symlink(outside, os.path.join(directory, "custom"))

            with self.assertRaisesRegex(RuntimeError, "symlinked Gogs data path"):
                gogs_steps._ensure_gogs_data_dirs(directory, directory, "/home/git")
            self.assertFalse(Path(directory, "data").exists())

    def test_setup_refuses_nested_filesystem_and_bind_before_mutating(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            data = root / "gogs"
            mount = data / "repositories" / "nested"
            mount.mkdir(parents=True)
            protected = mount / "project"
            protected.write_text("independent repository")
            saved = protected.stat()
            config = SetupConfig(host="host", username="gitadmin", system_type="server_web", gogs=[":3000", str(data)])
            for device, source_root in (("8:2", "/"), ("8:1", "/bind-source")):
                table = f"1 0 8:1 / / rw - ext4 /dev/fixture rw\n2 1 {device} {source_root} {mount} rw - ext4 /dev/fixture rw\n"
                with self.subTest(device=device), \
                     patch.object(service_storage, "open", mock_open(read_data=table), create=True), \
                     patch.object(gogs_steps, "run") as run, patch.object(gogs_steps.os, "chown") as chown:
                    with self.assertRaisesRegex(service_storage.StorageBoundaryError, "Nested mount"):
                        gogs_steps.setup_gogs(config)
                    run.assert_not_called()
                    chown.assert_not_called()
                self.assertEqual(protected.read_text(), "independent repository")
                self.assertEqual((protected.stat().st_uid, protected.stat().st_gid), (saved.st_uid, saved.st_gid))

    def test_ownership_walk_checks_mount_id_after_preflight(self):
        with tempfile.TemporaryDirectory() as directory:
            data = Path(directory) / "gogs"
            entry = data / "foreign-file"
            data.mkdir()
            entry.write_text("independent data")
            visits = 0
            changed = []

            def mount_id(fd):
                nonlocal visits
                if os.readlink(f"/proc/self/fd/{fd}") == str(entry):
                    visits += 1
                    if visits > 1:  # The first pass inspects existing entries.
                        return 2
                return 1

            with patch.object(service_storage, "mount_id", side_effect=mount_id), \
                 patch.object(gogs_steps, "_gogs_identity", return_value=SimpleNamespace(pw_uid=1234, pw_gid=1234)), \
                 patch.object(gogs_steps.os, "chown", side_effect=lambda path, *_: changed.append(os.readlink(path))):
                with self.assertRaisesRegex(service_storage.StorageBoundaryError, "Mount boundary crossed"):
                    gogs_steps._ensure_gogs_data_dirs(str(data), directory, "/home/git")
                self.assertNotIn(str(entry), changed)
            self.assertEqual(entry.read_text(), "independent data")

    def test_already_owned_data_dirs_skip_second_walk(self):
        with tempfile.TemporaryDirectory() as directory:
            data = Path(directory) / "gogs"
            data.mkdir()
            (data / "existing.txt").write_text("repo data")
            uid, gid = os.getuid(), os.getgid()
            walk_calls = 0
            original_walk = service_storage.StorageTree.walk

            def counting_walk(tree_self, *args, **kwargs):
                nonlocal walk_calls
                walk_calls += 1
                yield from original_walk(tree_self, *args, **kwargs)

            with (
                patch.object(service_storage.StorageTree, "walk", counting_walk),
                patch.object(gogs_steps, "_gogs_identity", return_value=SimpleNamespace(pw_uid=uid, pw_gid=gid)),
            ):
                gogs_steps._ensure_gogs_data_dirs(str(data), directory, "/home/git")
            self.assertEqual(walk_calls, 1)

    def test_dependencies_and_ssh_dropin_skip_noop_reruns(self):
        with (
            patch.object(gogs_steps, "missing_packages", return_value=[]),
            patch.object(gogs_steps, "run") as runner,
        ):
            gogs_steps._ensure_gogs_dependencies()
        runner.assert_not_called()

        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(gogs_steps, "GOGS_SSH_DROPIN_DIR", directory),
            patch.object(gogs_steps, "GOGS_SSH_DROPIN_FILE", os.path.join(directory, "gogs.conf")),
            patch.object(gogs_steps, "run", return_value=SimpleNamespace(returncode=0)) as runner,
        ):
            gogs_steps._configure_git_ssh_access()
            self.assertEqual(runner.call_count, 1)
            runner.reset_mock()
            gogs_steps._configure_git_ssh_access()
            runner.assert_not_called()

    def test_generate_app_ini_enables_external_ssh(self):
        config = SetupConfig(
            host="host.example.com",
            username="admin",
            system_type="server_web",
            enable_ssl=True,
            gogs=["git.example.com:3000", "/srv/gogs"],
        )

        with patch("web.gogs_steps._load_or_create_gogs_secret_key", return_value="secret-key"):
            content = gogs_steps.generate_gogs_app_ini(
                config,
                git_home="/home/git",
                data_path="/srv/gogs",
                domain="git.example.com",
                port=3000,
                backend_port=13000,
            )

        self.assertIn("EXTERNAL_URL = https://git.example.com:3000/", content)
        self.assertIn("HTTP_ADDR = 127.0.0.1", content)
        self.assertIn("HTTP_PORT = 13000", content)
        self.assertIn("LOCAL_ROOT_URL = http://127.0.0.1:13000/", content)
        self.assertIn("SSH_DOMAIN = git.example.com", content)
        self.assertIn("SSH_ROOT_PATH = /home/git/.ssh", content)
        self.assertIn("ROOT = /srv/gogs/repositories", content)
        self.assertIn("PATH = /srv/gogs/data/gogs.db", content)
        self.assertIn("[lfs]", content)
        self.assertIn("STORAGE = local", content)
        self.assertIn("OBJECTS_PATH = /srv/gogs/data/lfs-objects", content)
        self.assertIn("OBJECTS_TEMP_PATH = /srv/gogs/data/tmp/lfs-objects", content)
        self.assertIn("TEMP_PATH = /srv/gogs/data/tmp/uploads", content)
        self.assertIn("PATH = /srv/gogs/data/attachments", content)
        self.assertIn("AVATAR_UPLOAD_PATH = /srv/gogs/data/avatars", content)
        self.assertIn(
            "REPOSITORY_AVATAR_UPLOAD_PATH = /srv/gogs/data/repo-avatars",
            content,
        )
        self.assertIn("PROVIDER_CONFIG = /srv/gogs/data/sessions", content)
        self.assertIn("COOKIE_SECURE = true", content)
        self.assertIn("BRAND_NAME = Gogs", content)
        self.assertNotIn("APP_NAME =", content)
        self.assertIn("[log]\nROOT_PATH = /srv/gogs/log", content)
        self.assertIn("DISABLE_REGISTRATION = true", content)

    def test_hostless_app_ini_is_loopback_only_by_default(self):
        config = SetupConfig(
            host="10.0.0.41",
            username="admin",
            system_type="server_web",
            gogs=[":3000", "/srv/gogs"],
        )
        with patch("web.gogs_steps._load_or_create_gogs_secret_key", return_value="secret"):
            content = gogs_steps.generate_gogs_app_ini(
                config,
                git_home="/home/git",
                data_path="/srv/gogs",
                domain="",
                port=3000,
            )

        self.assertIn("HTTP_ADDR = 127.0.0.1", content)
        self.assertIn("EXTERNAL_URL = http://127.0.0.1:3000/", content)
        self.assertIn("COOKIE_SECURE = false", content)

    def test_hostless_private_source_app_ini_binds_for_firewalled_access(self):
        config = SetupConfig(
            host="10.0.0.41",
            username="admin",
            system_type="server_web",
            gogs=[":3000", "/srv/gogs"],
            gogs_sources=["192.168.0.0/24"],
        )
        with patch("web.gogs_steps._load_or_create_gogs_secret_key", return_value="secret"):
            content = gogs_steps.generate_gogs_app_ini(
                config,
                git_home="/home/git",
                data_path="/srv/gogs",
                domain="",
                port=3000,
            )

        self.assertIn("HTTP_ADDR = 0.0.0.0", content)
        self.assertIn("EXTERNAL_URL = http://10.0.0.41:3000/", content)

    def test_hostless_ssl_uses_public_tls_url_and_loopback_backend(self):
        config = SetupConfig(
            host="10.0.0.41",
            username="admin",
            system_type="server_web",
            gogs=[":3000", "/srv/gogs"],
            gogs_sources=["192.168.0.0/24"],
            enable_ssl=True,
        )
        with patch(
            "web.gogs_steps._load_or_create_gogs_secret_key",
            return_value="secret",
        ):
            content = gogs_steps.generate_gogs_app_ini(
                config,
                git_home="/home/git",
                data_path="/srv/gogs",
                domain="",
                port=3000,
                backend_port=13000,
            )

        self.assertIn("EXTERNAL_URL = https://10.0.0.41:3000/", content)
        self.assertIn("HTTP_ADDR = 127.0.0.1", content)
        self.assertIn("HTTP_PORT = 13000", content)
        self.assertIn("COOKIE_SECURE = true", content)

    def test_generic_ipv6_source_does_not_expose_ipv4_gogs_listener(self):
        config = SetupConfig(
            host="10.0.0.41",
            username="admin",
            system_type="server_web",
            gogs=[":3000", "/srv/gogs"],
            access_sources=["fc00::/7"],
        )
        with patch(
            "web.gogs_steps._load_or_create_gogs_secret_key",
            return_value="secret",
        ):
            content = gogs_steps.generate_gogs_app_ini(
                config,
                git_home="/home/git",
                data_path="/srv/gogs",
                domain="",
                port=3000,
            )

        self.assertIn("HTTP_ADDR = 127.0.0.1", content)
        self.assertIn("EXTERNAL_URL = http://127.0.0.1:3000/", content)

    @patch("web.gogs_steps._get_git_home", return_value="/home/git")
    def test_generate_service_uses_explicit_config_path(self, _home):
        content = gogs_steps.generate_gogs_service("/srv/gogs/custom/conf/app.ini")
        self.assertIn("WorkingDirectory=/opt/gogs/current", content)
        self.assertIn('ExecStart="/opt/gogs/current/gogs" web --config "/srv/gogs/custom/conf/app.ini"', content)
        self.assertIn('Environment="GOGS_WORK_DIR=/opt/gogs/current"', content)
        self.assertIn('Environment="GOGS_CUSTOM=/srv/gogs/custom"', content)
        self.assertIn("User=git", content)

    @patch("web.gogs_steps._get_git_home", return_value='/home/git "quoted" %n $HOME')
    def test_service_keeps_config_paths_as_one_literal_argument(self, _home):
        path = '/srv/git data "quoted" %n $CONFIG\\/custom/conf/app.ini'
        content = gogs_steps.generate_gogs_service(path)
        self.assertIn('--config "/srv/git data \\"quoted\\" %%n $$CONFIG\\\\/custom/conf/app.ini"', content)
        self.assertIn('Environment="HOME=/home/git \\"quoted\\" %%n $HOME"', content)
        self.assertIn('Environment="GOGS_CUSTOM=/srv/git data \\"quoted\\" %%n $CONFIG\\\\/custom"', content)

    def test_service_refuses_control_characters_in_account_home(self):
        with patch.object(gogs_steps, "_get_git_home", return_value="/home/git\nUser=root"):
            with self.assertRaisesRegex(ValueError, "control characters"):
                gogs_steps.generate_gogs_service("/srv/gogs/custom/conf/app.ini")

    def test_direct_nginx_http_redirects_to_https(self):
        content = gogs_steps.generate_gogs_nginx_config(
            "git.example.test",
            13000,
            public_tls_port=3000,
            forwarded_proto="$scheme",
            redirect_plain_http=True,
        )

        self.assertEqual(content.count("listen 80;"), 1)
        self.assertIn("return 301 https://$host:3000$request_uri;", content)
        self.assertIn("listen 3000 ssl;", content)
        self.assertNotIn("listen 443 ssl;", content)
        self.assertIn("proxy_pass http://127.0.0.1:13000;", content)

    def test_cloudflare_http_origin_proxies_without_redirect(self):
        content = gogs_steps.generate_gogs_nginx_config(
            "git.example.test",
            3000,
            public_tls_port=None,
            forwarded_proto="https",
            cloudflare_origin=True,
        )

        self.assertIn("listen 80;", content)
        self.assertNotIn("listen 443", content)
        self.assertNotIn("return 301", content)
        self.assertIn('map "$realip_remote_addr:$http_x_forwarded_proto"', content)
        self.assertIn("default $scheme;", content)
        self.assertIn('"127.0.0.1:https" https;', content)
        self.assertIn('"::1:https" https;', content)
        self.assertIn("proxy_set_header X-Forwarded-Proto $origin_proto_", content)

    def test_hostless_ssl_listens_on_requested_ipv4_port(self):
        content = gogs_steps.generate_gogs_nginx_config(
            "10.0.0.41",
            13000,
            public_tls_port=3000,
            forwarded_proto="$scheme",
            enable_ipv6=False,
        )

        self.assertIn("listen 0.0.0.0:3000 ssl;", content)
        self.assertNotIn("listen 443", content)
        self.assertNotIn("listen [::]", content)
        self.assertIn("proxy_pass http://127.0.0.1:13000;", content)

    def test_nginx_throttles_login_and_records_only_auth_failures(self):
        content = gogs_steps.generate_gogs_nginx_config(
            "git.example.test",
            3000,
            public_tls_port=None,
            forwarded_proto="https",
            client_ip="$http_cf_connecting_ip",
            cloudflare_origin=True,
        )

        self.assertIn("rate=5r/m", content)
        self.assertIn("/api/web/user/", content)
        self.assertIn("user/login", content)
        self.assertIn("limit_req_status 429;", content)
        self.assertIn("$http_authorization:$status", content)
        self.assertIn("basaltwater-auth-failure", content)
        self.assertIn(
            "log_format basaltwater_gogs_auth_",
            content,
        )
        self.assertNotIn("$http_authorization [$time_local]", content)
        self.assertIn(
            "proxy_set_header X-Real-IP $remote_addr;",
            content,
        )
        self.assertNotIn("$http_cf_connecting_ip", content)

    @patch("web.gogs_steps._get_git_home", return_value="/home/git")
    def test_admin_command_places_config_after_subcommand(self, _git_home):
        command = gogs_steps.build_gogs_admin_command(
            ["admin", "create-user", "--name", "admin"],
            "/srv/gogs/custom/conf/app.ini",
        )

        self.assertEqual(
            command,
            "cd /opt/gogs/current && "
            "runuser -u git -- env HOME=/home/git GOGS_WORK_DIR=/opt/gogs/current "
            "GOGS_CUSTOM=/srv/gogs/custom /opt/gogs/current/gogs "
            "admin create-user --config /srv/gogs/custom/conf/app.ini --name admin",
        )

    def test_admin_command_requires_subcommand(self):
        with self.assertRaisesRegex(ValueError, "requires 'admin' and a subcommand"):
            gogs_steps.build_gogs_admin_command(
                ["admin"],
                "/srv/gogs/custom/conf/app.ini",
            )

    @patch("web.gogs_steps.run")
    def test_wait_for_gogs_ready_retries_local_http(self, mock_run):
        mock_run.return_value = SimpleNamespace(returncode=0, stdout="", stderr="")

        gogs_steps._wait_for_gogs_ready(3000)

        command = mock_run.call_args.args[0]
        self.assertIn("--retry-all-errors", command)
        self.assertIn("--retry-max-time 30", command)
        self.assertIn("http://127.0.0.1:3000/", command)

    @patch("web.gogs_steps.run")
    def test_wait_for_gogs_ready_fails_when_http_never_responds(self, mock_run):
        mock_run.return_value = SimpleNamespace(returncode=7, stdout="", stderr="failed")

        with self.assertRaisesRegex(RuntimeError, "did not become HTTP-ready"):
            gogs_steps._wait_for_gogs_ready(3000)

    @patch("web.gogs_steps.get_ssl_cert_path", return_value=("/cert.pem", "/key.pem"))
    @patch("web.gogs_steps.run")
    def test_frontend_health_checks_requested_tls_port(self, mock_run, _cert_path):
        mock_run.return_value = SimpleNamespace(returncode=0, stdout="", stderr="")
        config = SetupConfig(
            host="192.168.0.51",
            username="admin",
            system_type="server_web",
            gogs=[":3000"],
            gogs_sources=["192.168.0.0/24"],
            enable_ssl=True,
        )

        gogs_steps._wait_for_gogs_frontend(config, "", 3000)

        command = mock_run.call_args.args[0]
        self.assertIn("--cacert /cert.pem", command)
        self.assertIn("--resolve 192.168.0.51:3000:127.0.0.1", command)
        self.assertIn("https://192.168.0.51:3000/", command)

    @patch("web.gogs_steps.get_ssl_cert_path", return_value=("/cert.pem", "/key.pem"))
    @patch("web.gogs_steps.run")
    def test_loopback_frontend_health_uses_certificate_loopback_san(
        self, mock_run, _cert_path
    ):
        mock_run.return_value = SimpleNamespace(returncode=0, stdout="", stderr="")
        config = SetupConfig(
            host="192.168.0.51",
            username="admin",
            system_type="server_web",
            gogs=[":3000"],
            enable_ssl=True,
        )

        gogs_steps._wait_for_gogs_frontend(config, "", 3000)

        command = mock_run.call_args.args[0]
        self.assertIn("--resolve 127.0.0.1:3000:127.0.0.1", command)
        self.assertIn("https://127.0.0.1:3000/", command)

    @patch("web.gogs_steps.run")
    def test_cloudflare_frontend_health_checks_private_origin(self, mock_run):
        mock_run.return_value = SimpleNamespace(returncode=0, stdout="", stderr="")
        config = SetupConfig(
            host="192.168.0.51",
            username="admin",
            system_type="server_web",
            gogs=["git.example.test:3000"],
            enable_cloudflare=True,
        )

        gogs_steps._wait_for_gogs_frontend(config, "git.example.test", 3000)

        command = mock_run.call_args.args[0]
        self.assertIn("Host: git.example.test", command)
        self.assertIn("http://127.0.0.1/", command)

    @patch("web.gogs_steps.run")
    def test_frontend_health_failure_stops_setup(self, mock_run):
        mock_run.return_value = SimpleNamespace(returncode=60, stdout="", stderr="")
        config = SetupConfig(
            host="192.168.0.51",
            username="admin",
            system_type="server_web",
            gogs=[":3000"],
            enable_ssl=True,
        )

        with self.assertRaisesRegex(RuntimeError, "public web endpoint"):
            gogs_steps._wait_for_gogs_frontend(config, "", 3000)


class TestGogsHostlessFirewall(unittest.TestCase):
    def test_source_exposure_requires_active_ufw(self):
        config = SetupConfig(
            host="10.0.0.41",
            username="admin",
            system_type="server_web",
            gogs=[":3000"],
            gogs_sources=["192.168.0.0/24"],
        )
        inactive = SimpleNamespace(returncode=1, stdout="", stderr="")
        with patch("web.gogs_steps.run", return_value=inactive):
            with self.assertRaisesRegex(RuntimeError, "requires an active UFW"):
                gogs_steps._reconcile_gogs_direct_firewall(config, 3000)

    def test_source_rules_are_verified_before_old_managed_rule_is_removed(self):
        config = SetupConfig(
            host="10.0.0.41",
            username="admin",
            system_type="server_web",
            gogs=[":3000"],
            gogs_sources=["192.168.0.0/24"],
        )
        active = SimpleNamespace(returncode=0, stdout="", stderr="")
        initial = SimpleNamespace(
            returncode=0,
            stdout=(
                "[ 1] 3000/tcp ALLOW IN Anywhere # gogs direct HTTP\n"
                "[ 2] 4000/tcp ALLOW IN 192.168.0.0/24 "
                "# basaltwater Gogs 4000/tcp source 192.168.0.0/24\n"
            ),
            stderr="",
        )
        updated = SimpleNamespace(
            returncode=0,
            stdout=(
                "[ 1] 3000/tcp ALLOW IN Anywhere # gogs direct HTTP\n"
                "[ 2] 4000/tcp ALLOW IN 192.168.0.0/24 "
                "# basaltwater Gogs 4000/tcp source 192.168.0.0/24\n"
                "[ 3] 3000/tcp ALLOW IN 192.168.0.0/24 "
                "# basaltwater Gogs 3000/tcp source 192.168.0.0/24\n"
            ),
            stderr="",
        )
        with patch(
            "web.gogs_steps.run",
            side_effect=[active, initial, active, updated, active, active,
                         SimpleNamespace(returncode=0, stdout=":INPUT DROP [0:0]\n")],
        ) as runner:
            gogs_steps._reconcile_gogs_direct_firewall(config, 3000)

        commands = [call.args[0] for call in runner.call_args_list]
        self.assertIn("ufw allow from 192.168.0.0/24", commands[2])
        self.assertEqual(commands[-3:], ["ufw --force delete 2", "ufw --force delete 1", ["iptables-save", "-t", "filter"]])

    def test_hostname_transition_removes_old_direct_and_web_rules(self):
        config = SetupConfig(
            host="git.example.test",
            username="admin",
            system_type="server_web",
            gogs=["git.example.test:3000"],
            enable_ssl=True,
        )
        active = SimpleNamespace(returncode=0, stdout="", stderr="")
        existing = SimpleNamespace(
            returncode=0,
            stdout=(
                "[ 1] 3000/tcp ALLOW IN 192.168.0.0/24 "
                "# basaltwater Gogs 3000/tcp source 192.168.0.0/24\n"
                "[ 2] 443/tcp ALLOW IN Anywhere # gogs web\n"
            ),
            stderr="",
        )
        with patch(
            "web.gogs_steps.run",
            side_effect=[active, existing, existing, active, active],
        ) as runner:
            gogs_steps._reconcile_gogs_direct_firewall(config, 3000)

        self.assertEqual(
            [call.args[0] for call in runner.call_args_list][-2:],
            ["ufw --force delete 2", "ufw --force delete 1"],
        )

    def test_inactive_ufw_does_not_retain_dormant_managed_rules(self):
        config = SetupConfig(
            host="git.example.test",
            username="admin",
            system_type="server_web",
            gogs=["git.example.test:3000"],
            enable_ssl=True,
        )
        inactive = SimpleNamespace(returncode=1, stdout="", stderr="")
        available = SimpleNamespace(returncode=0, stdout="/usr/sbin/ufw\n", stderr="")
        existing = SimpleNamespace(
            returncode=0,
            stdout="[ 1] 3000/tcp ALLOW IN Anywhere # gogs direct HTTP\n",
            stderr="",
        )
        deleted = SimpleNamespace(returncode=0, stdout="", stderr="")
        with patch(
            "web.gogs_steps.run",
            side_effect=[inactive, available, existing, deleted],
        ) as runner:
            gogs_steps._reconcile_gogs_direct_firewall(config, 3000)

        self.assertEqual(runner.call_args_list[-1].args[0], "ufw --force delete 1")


class TestGogsGitUser(unittest.TestCase):
    def test_existing_service_identity_must_be_unprivileged_before_account_mutations(self):
        with tempfile.TemporaryDirectory() as home:
            for uid, gid, primary in ((0, 1234, 1234), (1234, 0, 0), (1234, 1234, 4321)):
                account = SimpleNamespace(pw_name="git", pw_uid=uid, pw_gid=primary, pw_dir=home)
                group = SimpleNamespace(gr_name="git", gr_gid=gid)
                with self.subTest(uid=uid, gid=gid, primary=primary), \
                     patch.object(gogs_steps, "_get_git_home", return_value=home), \
                     patch.object(gogs_steps, "user_exists", return_value=True), \
                     patch.object(gogs_steps.pwd, "getpwnam", return_value=account), \
                     patch.object(gogs_steps.grp, "getgrnam", return_value=group), \
                     patch.object(gogs_steps, "run") as run:
                    with self.assertRaisesRegex(RuntimeError, "incompatible Gogs git user or group"):
                        gogs_steps._ensure_git_user()
                    run.assert_not_called()

    def test_account_system_or_shared_home_is_rejected_before_mutations(self):
        for path in ("/", "/home", "/etc/git", "//etc/git", "/root", "/opt/gogs", "/var/lib/basaltwater"):
            with (
                self.subTest(path=path),
                patch.object(gogs_steps, "_get_git_home", return_value=path),
                patch.object(gogs_steps, "run") as run,
                patch.object(gogs_steps, "user_exists") as user_exists,
            ):
                with self.assertRaisesRegex(ValueError, "dedicated data directory"):
                    gogs_steps._ensure_git_user()
                run.assert_not_called()
                user_exists.assert_not_called()

    def test_git_setup_does_not_recursively_reassign_unrelated_home_contents(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory) / 'git home "quoted" %n $HOME'
            home.mkdir()
            (home / ".ssh").mkdir()
            (home / "unrelated").touch()
            (home / ".ssh/other-key").touch()
            account = SimpleNamespace(pw_uid=1234, pw_gid=1234)
            changed = []
            with patch.object(gogs_steps.os, "chown", side_effect=lambda path, *_: changed.append(os.readlink(path))), \
                 patch.object(gogs_steps.os, "fchown", side_effect=lambda fd, *_: changed.append(os.readlink(f"/proc/self/fd/{fd}"))):
                gogs_steps._ensure_git_ssh_files(str(home), account)
            self.assertEqual(changed, [str(home / ".ssh/authorized_keys"), str(home / ".ssh"), str(home)])

    def test_gogs_dispatch_shell_and_existing_ssh_group_on_create_and_rerun(self):
        with tempfile.TemporaryDirectory() as home:
            for existing, group_exists in ((False, True), (True, True), (True, False)):
                with (
                    self.subTest(existing=existing, group_exists=group_exists),
                    patch.object(gogs_steps, "_get_git_home", return_value=home),
                    patch.object(gogs_steps, "user_exists", return_value=existing),
                    patch.object(gogs_steps, "_gogs_identity"),
                    patch.object(gogs_steps, "_ensure_git_ssh_files"),
                    patch.object(gogs_steps, "run", return_value=SimpleNamespace(
                        returncode=0 if group_exists else 2,
                    )) as runner,
                ):
                    gogs_steps._ensure_git_user()
                commands = [call.args[0] for call in runner.call_args_list]
                if existing:
                    self.assertIn("usermod -s /bin/sh git", commands)
                else:
                    self.assertIn(
                        f"useradd --create-home --home-dir {shlex.quote(home)} --shell /bin/sh git",
                        commands,
                    )
                self.assertEqual("usermod -aG remoteusers git" in commands, group_exists)
                self.assertIn("passwd -l git", commands)
                self.assertFalse(any("git-shell" in command for command in commands))

    def test_symlinked_home_or_ssh_paths_are_rejected_before_mutations(self):
        with tempfile.TemporaryDirectory() as directory:
            target = os.path.join(directory, "target")
            os.mkdir(target)
            for child in ("", ".ssh", ".ssh/authorized_keys"):
                with self.subTest(child=child):
                    home = os.path.join(directory, "git-home")
                    linked_path = os.path.join(home, child) if child else home
                    os.makedirs(os.path.dirname(linked_path), exist_ok=True)
                    os.symlink(target, linked_path)
                    try:
                        with (
                            patch.object(gogs_steps, "_get_git_home", return_value=home),
                            patch.object(gogs_steps, "run") as run,
                            patch.object(gogs_steps, "user_exists") as user_exists,
                        ):
                            with self.assertRaisesRegex(RuntimeError, "symlinked Gogs"):
                                gogs_steps._ensure_git_user()
                        run.assert_not_called()
                        user_exists.assert_not_called()
                    finally:
                        os.unlink(linked_path)


class TestGogsNginx(unittest.TestCase):
    def test_system_or_shared_data_roots_are_rejected_before_target_mutations(self):
        for path in ("/", "/etc", "//etc/nginx", "/etc/nginx", "/var/lib", "/home/admin", "/opt/basaltwater/state", "/opt/gogs/data", "/srv/../etc"):
            with self.subTest(path=path):
                config = SetupConfig(
                    host="192.168.0.51", username="admin", system_type="server_web",
                    gogs=["git.example.test", path], enable_cloudflare=True,
                )
                with patch.object(gogs_steps, "run") as run:
                    with self.assertRaisesRegex(ValueError, "dedicated data directory"):
                        gogs_steps.setup_gogs(config)
                run.assert_not_called()

    def test_dedicated_data_subdirectories_remain_valid(self):
        from lib.setup_rules.gogs import validate_gogs_settings

        for path in ("/srv/gogs", "/var/lib/gogs", "/data", "/home/git/gogs", "/opt/gogs-data"):
            with self.subTest(path=path):
                config = SetupConfig(
                    host="192.168.0.51", username="admin", system_type="server_web",
                    gogs=["git.example.test", path], enable_cloudflare=True,
                )
                validate_gogs_settings(config)

    def test_data_path_whitespace_is_validated_before_any_target_work(self):
        for path, message in ((" /srv/gogs", "absolute"),
                              ("/srv/gogs\n", "control characters"),
                              ("/srv/gogs\t", "control characters")):
            with self.subTest(path=path):
                config = SetupConfig(
                    host="192.168.0.51", username="admin", system_type="server_web",
                    gogs=["git.example.test", path], enable_cloudflare=True,
                )
                with (
                    patch.object(gogs_steps, "run", side_effect=AssertionError("No target commands before validation")) as run,
                    patch.object(gogs_steps, "_gogs_backing_filesystem", side_effect=AssertionError("No target probes before validation")) as filesystem,
                ):
                    with self.assertRaisesRegex(ValueError, message):
                        gogs_steps.setup_gogs(config)
                run.assert_not_called()
                filesystem.assert_not_called()

    def test_cloudflare_and_direct_tls_accept_lan_sources_but_public_acme_stays_unrestricted(self):
        from lib.setup_rules.gogs import validate_gogs_settings

        config = SetupConfig(
            host="192.168.0.51", username="admin", system_type="server_web",
            gogs=["git.example.test:443"], enable_ssl=True, enable_cloudflare=True,
            access_sources=["192.168.0.0/24"],
        )
        validate_gogs_settings(config)
        config.enable_cloudflare = False
        with self.assertRaisesRegex(ValueError, "public port 80"):
            validate_gogs_settings(config)

    def test_double_leading_slashes_do_not_hide_shared_data_overlap(self):
        from lib.setup_rules.gogs import validate_gogs_settings

        for data, share in (("//srv/gogs", "/srv/gogs/repositories"),
                            ("/srv/gogs", "//srv/gogs/repositories")):
            with self.subTest(data=data, share=share):
                config = SetupConfig(
                    host="192.168.0.51", username="admin", system_type="server_web",
                    gogs=["git.example.test", data], enable_cloudflare=True,
                    samba_shares=[["admin", "git-data", share]],
                )
                with self.assertRaisesRegex(ValueError, "must not overlap"):
                    validate_gogs_settings(config)

    def test_cloudflare_ssl_retains_direct_tls_without_requesting_acme_on_first_run(self):
        config = SetupConfig(
            host="192.168.0.51", username="admin", system_type="server_web",
            gogs=["git.example.test:443"], enable_ssl=True, enable_cloudflare=True,
        )
        completed = SimpleNamespace(returncode=0, stdout="", stderr="")
        with (
            patch.object(gogs_steps, "generate_self_signed_cert") as local_tls,
            patch.object(gogs_steps, "get_ssl_cert_path", return_value=("/fixture/cert", "/fixture/key")),
            patch.object(gogs_steps, "_remove_stale_gogs_nginx_sites"),
            patch.object(gogs_steps.os.path, "exists", return_value=True),
            patch.object(gogs_steps, "run", return_value=completed),
            patch.object(gogs_steps, "install_certbot") as certbot,
            patch.object(gogs_steps, "obtain_letsencrypt_certificate", side_effect=AssertionError("No origin ACME behind Cloudflare")) as acme,
            patch.object(gogs_steps, "setup_certificate_renewal") as renewal,
            patch.object(gogs_steps, "configure_nginx_auth_failure_ban"),
            patch.object(gogs_steps, "open", create=True) as files,
        ):
            gogs_steps._write_gogs_nginx_config(config, "git.example.test", 443, 13000)
        certbot.assert_not_called()
        acme.assert_not_called()
        renewal.assert_not_called()
        local_tls.assert_called_once_with("git.example.test", [])
        content = files.return_value.__enter__.return_value.write.call_args.args[0]
        self.assertIn("listen 80;", content)
        self.assertIn("listen 443 ssl;", content)
        self.assertNotIn("return 301", content)

    def test_invalid_nginx_configuration_fails_setup(self):
        config = SetupConfig(
            host="git.example.test",
            username="admin",
            system_type="server_web",
            gogs=["git.example.test:3000"],
            enable_ssl=True,
        )
        completed = SimpleNamespace(returncode=0, stdout="", stderr="")
        invalid = SimpleNamespace(returncode=1, stdout="", stderr="invalid")
        with (
            patch("web.gogs_steps.generate_self_signed_cert"),
            patch("web.gogs_steps._remove_stale_gogs_nginx_sites"),
            patch("web.gogs_steps.os.path.exists", return_value=True),
            patch("web.gogs_steps.run", side_effect=[completed, invalid]),
            patch.object(gogs_steps, "open", create=True),
            patch.object(
                gogs_steps,
                "generate_gogs_nginx_config",
                return_value="server {}\n",
            ),
        ):
            with self.assertRaisesRegex(RuntimeError, "nginx configuration test"):
                gogs_steps._write_gogs_nginx_config(
                    config,
                    "git.example.test",
                    3000,
                    13000,
                )

    def test_failed_certificate_issuance_fails_setup(self):
        config = SetupConfig(
            host="git.example.test",
            username="admin",
            system_type="server_web",
            gogs=["git.example.test:3000"],
            enable_ssl=True,
        )
        completed = SimpleNamespace(returncode=0, stdout="", stderr="")
        with (
            patch("web.gogs_steps.generate_self_signed_cert"),
            patch("web.gogs_steps._remove_stale_gogs_nginx_sites"),
            patch("web.gogs_steps.os.path.exists", return_value=True),
            patch("web.gogs_steps.run", return_value=completed),
            patch("web.gogs_steps.install_certbot"),
            patch(
                "web.gogs_steps.obtain_letsencrypt_certificate",
                return_value=False,
            ),
            patch.object(gogs_steps, "open", create=True),
        ):
            with self.assertRaisesRegex(RuntimeError, "TLS certificate"):
                gogs_steps._write_gogs_nginx_config(
                    config,
                    "git.example.test",
                    3000,
                    13000,
                )


class TestGogsRequiredSetupSteps(unittest.TestCase):
    def test_initial_admin_sends_both_password_sources_only_in_form_body(self):
        chosen = "chosen password&=+é"
        generated = "generated-password"
        for source in (chosen, None):
            for fail in (False, True):
                with self.subTest(source=source, fail=fail), tempfile.TemporaryDirectory() as temporary:
                    root = Path(temporary)
                    credentials = root / "password.json"
                    account = SimpleNamespace(pw_uid=1234, pw_gid=1234, pw_dir="/home/git")
                    installer = MagicMock()
                    process = MagicMock()
                    process.__enter__.return_value = installer
                    temp_factory = tempfile.TemporaryDirectory
                    config = SetupConfig(host="host", username="gitadmin", system_type="server_web",
                                         resolved_credentials=[["gogs", "", "gitadmin", source]] if source else None)

                    def perform(command, **kwargs):
                        self.assertIn("--unix-socket", command)
                        self.assertIn("http://localhost/install", command)
                        self.assertEqual(kwargs["stderr"], subprocess.DEVNULL)
                        selected = source or generated
                        self.assertNotIn(selected, str(command))
                        sock = Path(command[command.index("--unix-socket") + 1])
                        self.assertEqual(sock.parent.stat().st_mode & 0o777, 0o700)
                        ini = (sock.parent / "app.ini").read_text()
                        self.assertIn("PROTOCOL = unix\n", ini)
                        self.assertIn("UNIX_SOCKET_PERMISSION = 600\n", ini)
                        self.assertIn("INSTALL_LOCK = false\n", ini)
                        self.assertNotIn(selected, ini)
                        if "input_data" in kwargs:
                            self.assertIn("@-", command)
                            form = parse_qs(kwargs["input_data"])
                            self.assertEqual(form["admin_passwd"], [selected])
                            self.assertEqual(form["admin_confirm_passwd"], [selected])
                            self.assertEqual(form["admin_name"], ["gitadmin"])
                            self.assertEqual(json.loads(credentials.read_text())["password"], selected)
                            self.assertEqual(credentials.stat().st_mode & 0o777, 0o600)
                            if fail:
                                raise subprocess.TimeoutExpired([selected], 1, stderr=selected)
                        return SimpleNamespace(returncode=0)

                    with (
                        patch.object(gogs_steps.tempfile, "TemporaryDirectory", side_effect=lambda **_: temp_factory(dir=root)),
                        patch.object(gogs_steps.os, "chown"),
                        patch.object(gogs_steps.os, "fchown"),
                        patch.object(gogs_steps.subprocess, "Popen", return_value=process) as popen,
                        patch.object(gogs_steps, "run", side_effect=perform) as run,
                        patch.object(gogs_steps, "_gogs_identity", return_value=account),
                        patch.object(gogs_steps, "_gogs_admin_state", side_effect=[(0, 0), (1, 1)]) as state,
                        patch.object(gogs_steps, "is_service_active", return_value=False),
                        patch.object(gogs_steps, "generate_password", return_value=generated) as generate,
                        patch.object(gogs_steps, "GOGS_ADMIN_CREDENTIALS_FILE", str(credentials)),
                    ):
                        if fail:
                            with self.assertRaisesRegex(RuntimeError, "submission did not complete") as error:
                                gogs_steps._ensure_gogs_admin_account(config, str(root), account.pw_dir)
                            self.assertNotIn(source or generated, str(error.exception))
                            self.assertTrue(error.exception.__suppress_context__)
                        else:
                            gogs_steps._ensure_gogs_admin_account(config, str(root), account.pw_dir)
                        self.assertEqual(state.call_count, 1 if fail else 2)
                        self.assertEqual(generate.call_count, 0 if source else 1)
                        self.assertEqual(run.call_count, 2)
                        self.assertNotIn(source or generated, repr(popen.call_args))
                        self.assertEqual(popen.call_args.kwargs["user"], account.pw_uid)
                        self.assertEqual(popen.call_args.kwargs["umask"], 0o077)
                        installer.kill.assert_called_once()
                    self.assertEqual(list(root.iterdir()), [credentials])

    def test_existing_admin_password_is_preserved(self):
        config = SetupConfig(
            host="host",
            username="gitadmin",
            system_type="server_web",
            gogs=[":3000", "/srv/gogs"],
            share_credentials=[["gitadmin", "replacement-password"]],
        )

        with patch.object(gogs_steps, "_gogs_identity"), \
             patch.object(gogs_steps, "_gogs_admin_state", return_value=(2, 1)), \
             patch.object(gogs_steps, "_install_gogs_admin") as install, \
             patch.object(gogs_steps, "_write_admin_credentials") as write:
            gogs_steps._ensure_gogs_admin_account(config, "/srv/gogs", "/home/git")
        install.assert_not_called()
        write.assert_not_called()

    def test_existing_users_and_active_service_block_private_installer(self):
        config = SetupConfig(host="host", username="gitadmin", system_type="server_web")
        for state, active, message in (((1, 0), False, "already has users"), ((0, 0), True, "Stop Gogs")):
            with self.subTest(state=state), \
                 patch.object(gogs_steps, "_gogs_identity"), \
                 patch.object(gogs_steps, "_gogs_admin_state", return_value=state), \
                 patch.object(gogs_steps, "is_service_active", return_value=active), \
                 patch.object(gogs_steps, "_install_gogs_admin") as install:
                with self.assertRaisesRegex(RuntimeError, message):
                    gogs_steps._ensure_gogs_admin_account(config, "/srv/gogs", "/home/git")
                install.assert_not_called()

    def test_admin_state_checks_role_and_probes_as_git(self):
        account = SimpleNamespace(pw_uid=1234, pw_gid=2345)
        with tempfile.TemporaryDirectory() as temporary:
            data = Path(temporary) / "data"
            data.mkdir()
            path = data / "gogs.db"
            with closing(sqlite3.connect(path)) as database:
                database.execute("CREATE TABLE user (lower_name, type, is_admin, is_active, prohibit_login)")

                def sqlite_process(command, **kwargs):
                    self.assertIn("-readonly", command)
                    self.assertEqual(kwargs["user"], account.pw_uid)
                    self.assertEqual(kwargs["group"], account.pw_gid)
                    self.assertEqual(command[-2], str(path))
                    row = database.execute(command[-1]).fetchone()
                    return SimpleNamespace(stdout="|".join(map(str, row)))

                with patch.object(gogs_steps.subprocess, "run", side_effect=sqlite_process):
                    self.assertEqual(gogs_steps._gogs_admin_state("gitadmin", temporary, account), (0, 0))
                    database.execute("INSERT INTO user VALUES ('gitadmin', 0, 1, 1, 1)")
                    self.assertEqual(gogs_steps._gogs_admin_state("gitadmin", temporary, account), (1, -1))
                    database.execute("UPDATE user SET prohibit_login = 0")
                    self.assertEqual(gogs_steps._gogs_admin_state("gitadmin", temporary, account), (1, 1))

    def test_ssh_reload_failure_is_fatal(self):
        failed = SimpleNamespace(returncode=1, stdout="", stderr="failed")
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(gogs_steps, "GOGS_SSH_DROPIN_DIR", directory),
            patch.object(
                gogs_steps,
                "GOGS_SSH_DROPIN_FILE",
                os.path.join(directory, "gogs.conf"),
            ),
            patch("web.gogs_steps.run", return_value=failed),
        ):
            with self.assertRaisesRegex(RuntimeError, "Could not reload SSH"):
                gogs_steps._configure_git_ssh_access()
            with open(os.path.join(directory, "gogs.conf"), encoding="utf-8") as source:
                content = source.read()
            self.assertIn("Match User git\n", content)
            for restriction in (
                "PasswordAuthentication no", "KbdInteractiveAuthentication no",
                "PermitTTY no", "AllowAgentForwarding no", "AllowTcpForwarding no",
                "X11Forwarding no", "PermitTunnel no",
            ):
                self.assertIn(restriction, content)

    def test_post_setup_hook_refresh_failure_is_fatal(self):
        failed = SimpleNamespace(returncode=1, stdout="", stderr="failed")
        with patch("web.gogs_steps.run", return_value=failed):
            with self.assertRaisesRegex(RuntimeError, "authorized_keys"):
                gogs_steps._run_gogs_post_setup_commands("/srv/gogs/app.ini")

    @patch("web.gogs_steps._get_git_home", return_value="/home/git")
    def test_post_setup_commands_leave_private_setup_directory(self, _git_home):
        completed = SimpleNamespace(returncode=0, stdout="", stderr="")
        with (
            tempfile.TemporaryDirectory(prefix="gogs release ") as directory,
            patch.object(gogs_steps, "GOGS_CURRENT_DIR", directory),
            patch("web.gogs_steps.run", return_value=completed) as runner,
        ):
            config_path = "/srv/git data/custom/conf/app.ini"
            gogs_steps._run_gogs_post_setup_commands(config_path)

        self.assertEqual(runner.call_count, 2)
        for call, subcommand in zip(
            runner.call_args_list, ("rewrite-authorized-keys", "resync-hooks")
        ):
            tokens = shlex.split(call.args[0])
            self.assertEqual(
                tokens[:8],
                ["cd", directory, "&&", "runuser", "-u", "git", "--", "env"],
            )
            self.assertEqual(tokens[-4:], ["admin", subcommand, "--config", config_path])


class TestGogsStorageHealth(unittest.TestCase):
    def test_first_install_checks_database_after_initialization(self):
        with tempfile.TemporaryDirectory() as data_path:
            os.mkdir(os.path.join(data_path, "data"))
            database_path = Path(data_path) / "data/gogs.db"
            config = SetupConfig(host="host", username="admin", system_type="server_web", gogs=[":3000", data_path])

            def initialize(*args):
                self.assertFalse(database_path.exists())
                with closing(sqlite3.connect(database_path)) as database:
                    database.executescript("CREATE TABLE user (id INTEGER); CREATE TABLE repository (id INTEGER);")

            def run(command, **kwargs):
                if command.startswith("sqlite3 "):
                    self.assertTrue(database_path.is_file())
                    return SimpleNamespace(returncode=0, stdout="ok\n2\n")
                if command.startswith("df "):
                    return SimpleNamespace(returncode=0, stdout="Avail IAvail\n1048576 2048\n")
                return SimpleNamespace(returncode=0)

            with (
                patch.object(gogs_steps, "generate_gogs_app_ini", return_value="[server]\nHTTP_PORT = 3000\n"),
                patch.object(gogs_steps, "write_gogs_state"),
                patch.object(gogs_steps, "_configure_git_ssh_access"),
                patch.object(gogs_steps, "_remove_stale_gogs_nginx_sites", return_value=False),
                patch.object(gogs_steps, "generate_gogs_service", return_value="unit"),
                patch.object(gogs_steps, "replace_units"),
                patch.object(gogs_steps, "is_service_active", return_value=True),
                patch.object(gogs_steps, "_wait_for_gogs_ready", side_effect=lambda port: self.assertTrue(database_path.exists())),
                patch.object(gogs_steps, "_ensure_gogs_admin_account", side_effect=initialize),
                patch.object(gogs_steps, "_gogs_identity", return_value=SimpleNamespace(pw_uid=os.getuid(), pw_gid=os.getgid())),
                patch.object(gogs_steps, "_run_gogs_post_setup_commands"),
                patch.object(gogs_steps, "_gogs_backing_filesystem", return_value=("/dev/test", "ext4", data_path)),
                patch.object(gogs_steps, "_gogs_directory_usage", return_value=0),
                patch.object(gogs_steps, "_maybe_configure_firewall"),
                patch.object(gogs_steps, "run", side_effect=run) as runner,
            ):
                gogs_steps._complete_gogs_setup(
                    config, domain="", port=3000, backend_port=3000, data_path=data_path,
                    git_home="/home/git", config_path=os.path.join(data_path, "app.ini"),
                    mount_target=data_path,
                    tag_name="v1.2.4", archive_sha256="a" * 64,
                )
            self.assertTrue(any(call.args[0].startswith("sqlite3 -readonly ") for call in runner.call_args_list))

    def test_reports_local_capacity_and_usage(self):
        with tempfile.TemporaryDirectory() as data_path:
            for relative in (
                "data/lfs-objects",
                "data/attachments",
                "repositories",
                "log",
            ):
                os.makedirs(os.path.join(data_path, relative), exist_ok=True)
            with closing(sqlite3.connect(os.path.join(data_path, "data", "gogs.db"))) as database:
                database.executescript("CREATE TABLE user (id INTEGER); CREATE TABLE repository (id INTEGER);")

            def result_for(command: str, **_kwargs):
                if command.startswith("findmnt "):
                    stdout = json.dumps({"filesystems": [
                        {"source": "/dev/vdb1", "fstype": "ext4", "target": "/srv/gogs data"},
                    ]})
                elif command.startswith("sqlite3 "):
                    tokens = shlex.split(command)
                    self.assertEqual(tokens[1], "-readonly")
                    with closing(sqlite3.connect(Path(tokens[2]).as_uri() + "?mode=ro", uri=True)) as database:
                        stdout = "\n".join(
                            str(row[0]) for query in tokens[3].split(";") if query.strip()
                            for row in database.execute(query)
                        ) + "\n"
                elif command.startswith("df "):
                    stdout = " Avail IAvail\n 1048576 2048\n"
                elif command.startswith("du "):
                    stdout = "4096 path\n"
                else:
                    stdout = ""
                return SimpleNamespace(returncode=0, stdout=stdout, stderr="")

            with patch("web.gogs_steps.run", side_effect=result_for) as mock_run:
                health = gogs_steps.check_gogs_storage_health(data_path)

            commands = [call.args[0] for call in mock_run.call_args_list]

        self.assertEqual(health["filesystem"], "ext4")
        self.assertEqual(health["mount_target"], "/srv/gogs data")
        self.assertEqual(health["free_bytes"], 1048576)
        self.assertEqual(health["usage"]["lfs_objects"], 4096)
        self.assertFalse(
            any("data/tmp/lfs-objects" in command for command in commands)
        )
        self.assertFalse(any("data/tmp/uploads" in command for command in commands))
        repository_check = next(
            command
            for command in commands
            if "runuser -u git" in command and "/repositories" in command
        )
        self.assertIn(" -a -x ", repository_check)

    def test_missing_or_nonregular_database_is_rejected_without_creation(self):
        with tempfile.TemporaryDirectory() as data_path:
            os.mkdir(os.path.join(data_path, "data"))
            database_path = os.path.join(data_path, "data/gogs.db")
            target = os.path.join(data_path, "other.db")
            Path(target).touch()
            for kind in ("missing", "directory", "symlink"):
                with self.subTest(kind=kind):
                    if kind == "directory":
                        os.mkdir(database_path)
                    elif kind == "symlink":
                        os.rmdir(database_path)
                        os.symlink(target, database_path)
                    with (
                        patch.object(gogs_steps, "_gogs_backing_filesystem", return_value=("/dev/test", "ext4", data_path)),
                        patch.object(gogs_steps, "run", return_value=SimpleNamespace(returncode=0)) as runner,
                    ):
                        with self.assertRaisesRegex(RuntimeError, "existing regular file"):
                            gogs_steps.check_gogs_storage_health(data_path)
                    self.assertFalse(any(call.args[0].startswith("sqlite3 ") for call in runner.call_args_list))
                    if kind == "missing":
                        self.assertFalse(os.path.exists(database_path))

    def test_empty_or_incomplete_schema_and_failed_query_are_unhealthy(self):
        for schema, failed in (("", False), ("CREATE TABLE user (id INTEGER);", False),
                               ("CREATE TABLE unrelated (id INTEGER);", False), ("", True)):
            with self.subTest(schema=schema, failed=failed), tempfile.TemporaryDirectory() as data_path:
                os.mkdir(os.path.join(data_path, "data"))
                database_path = Path(data_path) / "data/gogs.db"
                with closing(sqlite3.connect(database_path)) as database:
                    database.executescript(schema)
                before = database_path.read_bytes()

                def run(command, **kwargs):
                    if not command.startswith("sqlite3 "):
                        return SimpleNamespace(returncode=0)
                    tokens = shlex.split(command)
                    self.assertEqual(tokens[1], "-readonly")
                    if failed:
                        return SimpleNamespace(returncode=1, stdout="", stderr="query failed")
                    with closing(sqlite3.connect(database_path.as_uri() + "?mode=ro", uri=True)) as database:
                        stdout = "\n".join(
                            str(row[0]) for query in tokens[3].split(";") if query.strip()
                            for row in database.execute(query)
                        ) + "\n"
                    return SimpleNamespace(returncode=0, stdout=stdout)

                with (
                    patch.object(gogs_steps, "_gogs_backing_filesystem", return_value=("/dev/test", "ext4", data_path)),
                    patch.object(gogs_steps, "run", side_effect=run),
                ):
                    with self.assertRaisesRegex(RuntimeError, "integrity or core schema"):
                        gogs_steps.check_gogs_storage_health(data_path)
                self.assertEqual(database_path.read_bytes(), before)

    def test_rejects_cifs_live_data(self):
        result = SimpleNamespace(
            returncode=0,
            stdout='{"filesystems": [{"source": "//server/share", "fstype": "cifs", "target": "/srv/gogs"}]}',
            stderr="",
        )
        with patch("web.gogs_steps.run", return_value=result):
            with self.assertRaisesRegex(RuntimeError, "cannot use CIFS"):
                gogs_steps.check_gogs_storage_health("/srv/gogs")


class TestGogsSetupRollback(unittest.TestCase):
    def test_restores_previous_release_and_state_after_failed_activation(self):
        completed = SimpleNamespace(returncode=0, stdout="", stderr="")
        with (
            patch("web.gogs_steps.os.path.exists", return_value=True),
            patch("web.gogs_steps.run", return_value=completed) as runner,
            patch("web.gogs_steps.write_gogs_state") as write_state,
            patch("web.gogs_steps.is_service_active", return_value=True),
            patch("builtins.open", mock_open(read_data="RUN_USER = git\n[server]\nHTTP_PORT = 4321\n[security]\nSECRET_KEY = %secret\n")),
        ):
            gogs_steps._rollback_failed_gogs_setup(
                "v1.2.3",
                "b" * 64,
                "/srv/gogs",
                "/srv/gogs/custom/conf/app.ini",
            )

        commands = [call.args[0] for call in runner.call_args_list]
        self.assertEqual(
            commands[:2],
            [
                f"ln -sfn /opt/gogs/releases/v1.2.3-{'b' * 12} /opt/gogs/current",
                "systemctl restart gogs",
            ],
        )
        self.assertIn("http://127.0.0.1:4321/", commands[2])
        self.assertIn("--retry-max-time 30", commands[2])
        write_state.assert_called_once_with(
            "v1.2.3",
            "/srv/gogs",
            "/srv/gogs/custom/conf/app.ini",
            "b" * 64,
        )

    def test_failed_initial_install_is_stopped(self):
        completed = SimpleNamespace(returncode=0, stdout="", stderr="")
        with patch("web.gogs_steps.run", return_value=completed) as runner:
            gogs_steps._rollback_failed_gogs_setup(
                None,
                None,
                "/srv/gogs",
                "/srv/gogs/custom/conf/app.ini",
            )

        runner.assert_called_once_with("systemctl stop gogs")

    def test_rollback_activation_failure_does_not_report_restoration(self):
        for failed_command in ("ln -sfn", "systemctl restart"):
            with self.subTest(command=failed_command):
                def run(command, **kwargs):
                    if command.startswith(failed_command):
                        self.assertTrue(kwargs.get("check", True))
                        raise RuntimeError("rollback command failed")
                    return SimpleNamespace(returncode=0)
                with (
                    patch("web.gogs_steps.os.path.exists", return_value=True),
                    patch("web.gogs_steps.run", side_effect=run),
                    patch("web.gogs_steps.write_gogs_state"),
                    patch("builtins.print") as output,
                ):
                    with self.assertRaisesRegex(RuntimeError, "rollback command failed"):
                        gogs_steps._rollback_failed_gogs_setup(
                            "v1.2.3", "b" * 64, "/srv/gogs", "/srv/gogs/custom/conf/app.ini",
                        )
                output.assert_not_called()

    def test_inactive_restored_service_is_an_incomplete_rollback(self):
        with (
            patch("web.gogs_steps.os.path.exists", return_value=True),
            patch("web.gogs_steps.run"),
            patch("web.gogs_steps.write_gogs_state"),
            patch("web.gogs_steps.is_service_active", return_value=False),
            patch("builtins.print") as output,
        ):
            with self.assertRaisesRegex(RuntimeError, "rollback did not restore"):
                gogs_steps._rollback_failed_gogs_setup(
                    "v1.2.3", "b" * 64, "/srv/gogs", "/srv/gogs/custom/conf/app.ini",
                )
        output.assert_not_called()

    def test_active_but_http_unready_rollback_does_not_report_restoration(self):
        def run(command, **kwargs):
            return SimpleNamespace(returncode=7 if command.startswith("curl ") else 0)

        with (
            patch("web.gogs_steps.os.path.exists", return_value=True),
            patch("web.gogs_steps.run", side_effect=run) as runner,
            patch("web.gogs_steps.write_gogs_state") as state,
            patch("web.gogs_steps.is_service_active", return_value=True),
            patch("builtins.open", mock_open(read_data="[server]\nHTTP_PORT = 13000\n")),
            patch("builtins.print") as output,
        ):
            with self.assertRaisesRegex(RuntimeError, "HTTP-ready"):
                gogs_steps._rollback_failed_gogs_setup(
                    "v1.2.3", "b" * 64, "/srv/gogs", "/srv/gogs/custom/conf/app.ini",
                )
        self.assertIn("http://127.0.0.1:13000/", runner.call_args.args[0])
        state.assert_called_once_with("v1.2.3", "/srv/gogs", "/srv/gogs/custom/conf/app.ini", "b" * 64)
        output.assert_not_called()

    def test_invalid_rollback_backend_port_never_probes_or_reports_restored(self):
        for value in ("invalid", "0", "65536", ""):
            with (
                self.subTest(value=value),
                patch("web.gogs_steps.os.path.exists", return_value=True),
                patch("web.gogs_steps.run") as runner,
                patch("web.gogs_steps.write_gogs_state"),
                patch("web.gogs_steps.is_service_active", return_value=True),
                patch("builtins.open", mock_open(read_data=f"[server]\nHTTP_PORT = {value}\n")),
                patch("builtins.print") as output,
            ):
                with self.assertRaisesRegex(RuntimeError, "valid backend HTTP port"):
                    gogs_steps._rollback_failed_gogs_setup(
                        "v1.2.3", "b" * 64, "/srv/gogs", "/srv/gogs/custom/conf/app.ini",
                    )
            self.assertFalse(any(call.args[0].startswith("curl ") for call in runner.call_args_list))
            output.assert_not_called()

    def test_setup_preserves_failure_or_cancellation_with_rollback_evidence(self):
        config = SetupConfig(host="host", username="admin", system_type="server_web", gogs=[":3000", "/srv/gogs"])
        for failure_type, recovery_type in ((RuntimeError, None), (RuntimeError, RuntimeError),
                                             (KeyboardInterrupt, RuntimeError), (SystemExit, None),
                                             (RuntimeError, KeyboardInterrupt)):
            failure = failure_type("setup activation failed")
            recovery = recovery_type("HTTP recovery failed") if recovery_type else None
            expected = recovery if recovery is not None and not isinstance(recovery, Exception) else failure
            with (
                self.subTest(failure=failure_type, recovery=recovery_type),
                patch("common.storage_steps.assert_declared_storage_mount"),
                patch.object(gogs_steps, "_gogs_backing_filesystem", return_value=("/dev/test", "ext4", "/srv")),
                patch.object(gogs_steps, "_check_git_home"),
                patch.object(gogs_steps, "_get_git_home", return_value="/home/git"),
                patch.object(gogs_steps, "_reconcile_gogs_direct_firewall"),
                patch.object(gogs_steps, "_ensure_gogs_dependencies"),
                patch.object(gogs_steps, "_ensure_git_user", return_value="/home/git"),
                patch.object(gogs_steps, "_ensure_gogs_data_dirs", return_value="/srv/gogs/custom/conf/app.ini"),
                patch.object(gogs_steps, "_load_gogs_state", return_value={"tag_name": "v1.2.3", "archive_sha256": "b" * 64}),
                patch.object(gogs_steps, "install_or_update_gogs_release", return_value=("v1.2.4", True, "a" * 64)),
                patch.object(gogs_steps, "_complete_gogs_setup", side_effect=failure),
                patch.object(gogs_steps, "_rollback_failed_gogs_setup", side_effect=recovery) as rollback,
            ):
                with self.assertRaises(type(expected)) as error:
                    gogs_steps.setup_gogs(config)
            self.assertIs(error.exception, expected)
            rollback.assert_called_once_with("v1.2.3", "b" * 64, "/srv/gogs", "/srv/gogs/custom/conf/app.ini")
            if recovery:
                self.assertIn("HTTP recovery failed", "\n".join(error.exception.__notes__))


class TestConfigureAutoUpdateGogs(unittest.TestCase):
    @patch("common.common_steps.configure_maintenance_timer")
    def test_configures_gogs_auto_update_timer(self, mock_configure):
        config = SetupConfig(host="host", username="user", system_type="server_web", gogs=["git.example.com"])
        common_steps.configure_auto_update_gogs(config)
        mock_configure.assert_called_once_with(
            service_name="auto-update-gogs",
            service_desc="Auto-update Gogs service",
            timer_desc="Auto-update Gogs weekly",
            script_path="/opt/basaltwater/common/service_tools/auto_update_gogs.py",
            schedule="Sun *-*-* 05:30:00",
            check_path="/usr/local/bin/gogs",
            check_name="Gogs",
            purpose="auto-update",
        )


if __name__ == "__main__":
    unittest.main()

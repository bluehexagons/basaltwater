"""Tests for verified Godot installation, configuration, and maintenance."""

from __future__ import annotations

import hashlib
import io
import os
from pathlib import Path
import shlex
import subprocess
from types import SimpleNamespace
import tarfile
import tempfile
import unittest
import zipfile
from unittest.mock import call, patch

from common import godot_steps
from common.service_tools import auto_update_godot
from lib.arg_parser import create_setup_argument_parser
from lib.config import SetupConfig
from lib.system_types import get_steps_for_system_type


class TestGodotSetup(unittest.TestCase):
    def test_parser_and_config_commands_preserve_godot_selection(self):
        parser = create_setup_argument_parser("test")
        args = parser.parse_args(["example.com", "--godot"])
        self.assertTrue(args.install_godot)

        config = SetupConfig(
            host="example.com",
            username="agent",
            system_type="agent_vm",
            install_godot=True,
        )
        self.assertIn("--godot", config.to_remote_args())
        self.assertIn("--godot", config.to_setup_command())
        self.assertTrue(config.to_dict()["install_godot"])
        restored = SetupConfig.from_dict(
            "example.com",
            "agent_vm",
            config.to_dict(),
        )
        self.assertTrue(restored.install_godot)

    def test_repeatable_bundle_selection_enables_godot_and_round_trips(self):
        parser = create_setup_argument_parser("test")
        args = parser.parse_args(
            [
                "example.com",
                "--godot-bundle",
                "web",
                "--godot-bundle",
                "publishing",
            ]
        )
        self.assertEqual(args.godot_bundles, ["web", "publishing"])
        with (
            patch("lib.system_utils.get_current_username", return_value="agent"),
            patch("lib.system_utils.get_local_timezone", return_value="UTC"),
        ):
            parsed_config = SetupConfig.from_args(args, "agent_vm")
        self.assertTrue(parsed_config.install_godot)
        self.assertEqual(parsed_config.godot_bundles, ["web", "publishing"])

        config = SetupConfig(
            host="example.com",
            username="agent",
            system_type="agent_vm",
            godot_bundles=["web", "publishing", "web"],
        )
        self.assertTrue(config.install_godot)
        self.assertEqual(config.godot_bundles, ["web", "publishing"])
        self.assertIn("--godot-bundle web", config.to_remote_args())
        self.assertIn("--godot-bundle publishing", config.to_setup_command())
        restored = SetupConfig.from_dict(
            "example.com",
            "agent_vm",
            config.to_dict(),
        )
        self.assertEqual(restored.godot_bundles, ["web", "publishing"])
        self.assertTrue(restored.install_godot)

    def test_unsupported_bundle_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "--godot-bundle must be one of"):
            SetupConfig(
                host="example.com",
                username="agent",
                system_type="agent_vm",
                godot_bundles=["android"],
            )

    def test_publishing_bundle_rejects_root_account(self):
        with self.assertRaisesRegex(ValueError, "requires a non-root setup user"):
            SetupConfig(
                host="example.com",
                username="root",
                system_type="agent_vm",
                godot_bundles=["publishing"],
            )

    def test_registered_bundle_state_validates_https_identities(self):
        with patch.object(
            godot_steps,
            "read_godot_bundle_state",
            return_value={
                "bundles": ["web"],
                "users": ["agent"],
                "web_identities": ["Games.Example", "192.0.2.10"],
            },
        ):
            bundles, users, identities = godot_steps._validated_registered_bundles()

        self.assertEqual(bundles, ["web"])
        self.assertEqual(users, ["agent"])
        self.assertEqual(identities, ["games.example", "192.0.2.10"])

    def test_legacy_web_bundle_registration_discovers_https_identity(self):
        with (
            patch.object(
                godot_steps,
                "_validated_registered_bundles",
                return_value=(["web"], ["agent"], []),
            ),
            patch.object(
                godot_steps,
                "_validated_registered_web_access_sources",
                return_value=["192.0.2.0/24"],
            ),
            patch(
                "common.godot_web_steps.discover_local_web_identities",
                return_value=["godot-vm", "127.0.0.1"],
            ),
            patch.object(godot_steps, "write_godot_bundle_state") as write_state,
            patch.object(
                godot_steps,
                "_install_selected_godot_bundles",
                return_value=True,
            ) as install_bundles,
        ):
            changed = godot_steps.update_registered_godot_bundles()

        self.assertTrue(changed)
        write_state.assert_called_once_with(
            ["web"],
            ["agent"],
            ["godot-vm", "127.0.0.1"],
            ["192.0.2.0/24"],
        )
        install_bundles.assert_called_once_with(
            ["web"],
            ["agent"],
            ["godot-vm", "127.0.0.1"],
            ["192.0.2.0/24"],
        )

    def test_web_identity_repair_keeps_publishing_registered_for_separate_maintenance(self):
        with (patch.object(godot_steps, "_validated_registered_bundles",
                           return_value=(["web", "publishing"], ["agent"], [])),
              patch.object(godot_steps, "_validated_registered_web_access_sources", return_value=[]),
              patch("common.godot_web_steps.discover_local_web_identities", return_value=["games.example"]),
              patch.object(godot_steps, "write_godot_bundle_state") as save,
              patch.object(godot_steps, "_install_selected_godot_bundles") as install):
            godot_steps.update_registered_godot_bundles(include_publishing=False)
        self.assertEqual(save.call_args.args[0], ["web", "publishing"])
        self.assertEqual(install.call_args.args[0], ["web"])

    def test_agent_profile_can_add_graphical_and_headless_godot_steps(self):
        for system_type in ("agent_vm", "agent_workstation"):
            with self.subTest(system_type=system_type):
                config = SetupConfig(
                    host="host",
                    username="agent",
                    system_type=system_type,
                    install_godot=True,
                )
                step_names = [
                    name for name, _step in get_steps_for_system_type(config)
                ]
                self.assertIn("Installing Godot Engine (latest stable)", step_names)
                self.assertIn("Configuring Godot auto-update", step_names)

    def test_bundle_step_runs_after_engine_and_before_auto_update(self):
        config = SetupConfig(
            host="host",
            username="agent",
            system_type="agent_vm",
            godot_bundles=["web", "publishing"],
        )
        step_names = [name for name, _step in get_steps_for_system_type(config)]
        engine_index = step_names.index("Installing Godot Engine (latest stable)")
        bundle_index = step_names.index(
            "Installing Godot bundles (web, publishing)"
        )
        updater_index = step_names.index("Configuring Godot auto-update")
        self.assertLess(engine_index, bundle_index)
        self.assertLess(bundle_index, updater_index)

    @patch("common.godot_steps.fetch_latest_verified_github_release_asset")
    def test_release_selector_matches_official_linux_asset(self, mock_fetch):
        mock_fetch.return_value = (
            "4.7.2-stable",
            "https://github.com/godotengine/godot/releases/download/4.7.2-stable/godot.zip",
            "a" * 64,
        )

        self.assertEqual(
            godot_steps.fetch_latest_godot_release("x86_64"),
            mock_fetch.return_value,
        )
        matcher = mock_fetch.call_args.kwargs["asset_matches"]
        self.assertTrue(
            matcher(
                "4.7.2-stable",
                "Godot_v4.7.2-stable_linux.x86_64.zip",
            )
        )
        self.assertFalse(
            matcher(
                "4.7.2-stable",
                "Godot_v4.7.2-stable_linux.x86_64_mono.zip",
            )
        )

    @patch("lib.release_management.fetch_github_releases")
    def test_arm64_release_prefers_newest_godot_4_over_recent_backports(self, mock_fetch):
        tags = ("3.6.3-stable", "4.6.10-stable", "4.8-rc1", "4.7-stable", "4.7.2-stable")
        mock_fetch.return_value = [
            {"tag_name": tag, "assets": [{
                "name": f"Godot_v{tag}_linux.arm64.zip",
                "browser_download_url": f"https://example.test/{tag}.zip",
                "digest": f"sha256:{'a' * 64}",
            }]}
            for tag in tags
        ]

        self.assertEqual(godot_steps.fetch_latest_godot_release("arm64")[0], "4.7.2-stable")

    def test_engine_update_keeps_newer_installed_release(self):
        with tempfile.TemporaryDirectory() as directory:
            releases = Path(directory) / "releases"
            current = Path(directory) / "current"
            installed = releases / f"4.8-stable-{'a' * 12}"
            installed.mkdir(parents=True)
            (installed / "godot").touch()
            current.symlink_to(installed)
            with (
                patch.object(godot_steps, "GODOT_RELEASES_DIR", str(releases)),
                patch.object(godot_steps, "GODOT_CURRENT_DIR", str(current)),
                patch.object(godot_steps, "detect_release_arch", return_value="arm64"),
                patch.object(godot_steps, "fetch_latest_godot_release", return_value=(
                    "4.7.2-stable", "https://example.test/godot.zip", "b" * 64,
                )),
                patch.object(godot_steps, "read_godot_state", return_value={
                    "tag_name": "4.8-stable", "archive_sha256": "a" * 64,
                }),
                patch.object(godot_steps, "run") as run,
            ):
                self.assertEqual(godot_steps.install_or_update_godot_release(),
                                 ("4.8-stable", False, "a" * 64))
                (installed / "godot").unlink()
                with self.assertRaisesRegex(RuntimeError, "newer Godot release disagrees"):
                    godot_steps.install_or_update_godot_release()
            run.assert_not_called()

    @patch("common.godot_steps.fetch_latest_verified_github_release_asset")
    def test_web_template_selector_matches_exact_engine_release(self, mock_fetch):
        mock_fetch.return_value = (
            "4.7.2-stable",
            "https://github.com/godotengine/godot/releases/download/templates.tpz",
            "b" * 64,
        )

        self.assertEqual(
            godot_steps.fetch_godot_export_templates("4.7.2-stable"),
            mock_fetch.return_value,
        )
        matcher = mock_fetch.call_args.kwargs["asset_matches"]
        self.assertTrue(
            matcher(
                "4.7.2-stable",
                "Godot_v4.7.2-stable_export_templates.tpz",
            )
        )
        self.assertFalse(
            matcher(
                "4.7.1-stable",
                "Godot_v4.7.1-stable_export_templates.tpz",
            )
        )

    def test_verified_archive_extracts_only_expected_binary(self):
        with tempfile.TemporaryDirectory() as temporary_dir:
            archive_path = os.path.join(temporary_dir, "godot.zip")
            release_dir = os.path.join(temporary_dir, "release")
            member_name = "Godot_v4.7.2-stable_linux.x86_64"
            with zipfile.ZipFile(archive_path, "w") as archive:
                archive.writestr(member_name, b"godot-binary")
                archive.writestr("unrelated", b"not-installed")
            with open(archive_path, "rb") as archive_file:
                expected_sha256 = hashlib.sha256(archive_file.read()).hexdigest()

            binary_path = godot_steps._extract_verified_binary(
                archive_path,
                expected_sha256=expected_sha256,
                binary_member=member_name,
                release_dir=release_dir,
            )

            with open(binary_path, "rb") as binary_file:
                self.assertEqual(binary_file.read(), b"godot-binary")
            self.assertTrue(os.stat(binary_path).st_mode & 0o111)
            self.assertFalse(os.path.exists(os.path.join(release_dir, "unrelated")))

    def test_web_templates_are_range_downloaded_without_full_archive(self):
        with tempfile.TemporaryDirectory() as temporary_dir:
            archive_path = os.path.join(temporary_dir, "templates.tpz")
            releases_dir = os.path.join(temporary_dir, "releases")
            release_dir = os.path.join(releases_dir, "4.7.2.stable-digest")
            with zipfile.ZipFile(archive_path, "w") as archive:
                archive.writestr("templates/version.txt", "4.7.2.stable\n")
                for file_name in godot_steps._GODOT_WEB_TEMPLATE_FILES:
                    archive.writestr(f"templates/{file_name}", file_name.encode())
                archive.writestr(
                    "templates/linux_release.x86_64",
                    b"not-installed"
                    * (godot_steps._REMOTE_ZIP_TAIL_SIZE // len(b"not-installed") + 1),
                )
            archive_size = os.path.getsize(archive_path)
            requested_ranges: list[tuple[int, int]] = []

            def copy_range(
                _download_url: str,
                start: int,
                end: int,
                destination_path: str,
                *,
                label: str,
            ) -> None:
                del label
                requested_ranges.append((start, end))
                with open(archive_path, "rb") as source:
                    source.seek(start)
                    payload = source.read(end - start + 1)
                with open(destination_path, "wb") as destination:
                    destination.write(payload)

            with (
                patch.object(
                    godot_steps,
                    "GODOT_EXPORT_TEMPLATE_RELEASES_DIR",
                    releases_dir,
                ),
                patch.object(
                    godot_steps,
                    "_remote_https_content_length",
                    return_value=archive_size,
                ),
                patch.object(
                    godot_steps,
                    "_download_https_range",
                    side_effect=copy_range,
                ),
            ):
                godot_steps._download_remote_web_templates(
                    "https://example.test/templates.tpz",
                    expected_version="4.7.2.stable",
                    release_dir=release_dir,
                )

            self.assertTrue(os.path.isfile(os.path.join(release_dir, "web_release.zip")))
            self.assertFalse(
                os.path.exists(os.path.join(release_dir, "linux_release.x86_64"))
            )
            self.assertTrue(requested_ranges)
            self.assertTrue(
                all(end - start + 1 < archive_size for start, end in requested_ranges)
            )

    @patch("common.godot_steps.run")
    def test_template_content_length_uses_final_redirect_header(self, mock_run):
        mock_run.return_value.stdout = (
            "HTTP/2 302\r\ncontent-length: 0\r\n\r\n"
            "HTTP/2 200\r\ncontent-length: 1281349702\r\n\r\n"
        )

        self.assertEqual(
            godot_steps._remote_https_content_length(
                "https://example.test/templates.tpz"
            ),
            1281349702,
        )

    def test_template_range_rejects_server_ignoring_range(self):
        with tempfile.TemporaryDirectory() as temporary_dir:
            destination_path = os.path.join(temporary_dir, "range.bin")

            def write_oversized_response(*_args, **_kwargs):
                with open(destination_path, "wb") as destination:
                    destination.write(b"not one byte")

            with patch("common.godot_steps.run", side_effect=write_oversized_response):
                with self.assertRaisesRegex(RuntimeError, "did not honor"):
                    godot_steps._download_https_range(
                        "https://example.test/templates.tpz",
                        0,
                        0,
                        destination_path,
                        label="test range",
                    )

    @patch("common.godot_steps.fetch_latest_verified_github_release_asset")
    def test_butler_selector_matches_linux_architecture(self, mock_fetch):
        mock_fetch.return_value = (
            "v15.30.0",
            "https://github.com/itchio/butler/releases/download/butler.zip",
            "c" * 64,
        )
        self.assertEqual(
            godot_steps.fetch_latest_butler_release("arm64"),
            mock_fetch.return_value,
        )
        matcher = mock_fetch.call_args.kwargs["asset_matches"]
        self.assertTrue(matcher("v15.30.0", "butler-linux-arm64.zip"))
        self.assertFalse(matcher("v15.30.0", "butler-linux-amd64.zip"))

    def test_verified_butler_archive_extracts_only_runtime_files(self):
        with tempfile.TemporaryDirectory() as temporary_dir:
            archive_path = os.path.join(temporary_dir, "butler.zip")
            releases_dir = os.path.join(temporary_dir, "releases")
            release_dir = os.path.join(releases_dir, "v15.30.0-digest")
            with zipfile.ZipFile(archive_path, "w") as archive:
                for file_name in ("butler", "7z.so", "libc7zip.so"):
                    archive.writestr(f"linux-amd64/{file_name}", file_name.encode())
                archive.writestr("linux-amd64/unrelated", b"not-installed")
            with open(archive_path, "rb") as archive_file:
                expected_sha256 = hashlib.sha256(archive_file.read()).hexdigest()

            with patch.object(godot_steps, "BUTLER_RELEASES_DIR", releases_dir):
                hashes = godot_steps._extract_verified_butler_archive(
                    archive_path,
                    expected_sha256=expected_sha256,
                    asset_arch="amd64",
                    release_dir=release_dir,
                )

            self.assertTrue(os.access(os.path.join(release_dir, "butler"), os.X_OK))
            self.assertFalse(os.path.exists(os.path.join(release_dir, "unrelated")))
            self.assertEqual(hashes["butler"], hashlib.sha256(b"butler").hexdigest())
            Path(release_dir, "butler").write_bytes(b"changed")
            with (patch.object(godot_steps, "BUTLER_RELEASES_DIR", releases_dir),
                  self.assertRaisesRegex(RuntimeError, "disagrees with the verified archive")):
                godot_steps._extract_verified_butler_archive(
                    archive_path, expected_sha256=expected_sha256, asset_arch="amd64", release_dir=release_dir)

    def test_current_butler_release_repairs_private_mode_without_redownloading(self):
        with tempfile.TemporaryDirectory() as temporary_dir:
            root = Path(temporary_dir) / "butler"
            root.mkdir(mode=0o700)
            sha = "0" * 64
            release = root / "releases" / ("v15.30.0-" + sha[:12])
            release.parent.mkdir(mode=0o700)
            release.mkdir(mode=0o700)
            for name in ("butler", "7z.so", "libc7zip.so"):
                (release / name).write_bytes(name.encode())
                (release / name).chmod(0o755 if name == "butler" else 0o644)
            current = root / "current"
            current.symlink_to(release, target_is_directory=True)
            with patch.object(godot_steps, "BUTLER_INSTALL_ROOT", str(root)), \
                    patch.object(godot_steps, "BUTLER_RELEASES_DIR", str(release.parent)), \
                    patch.object(godot_steps, "BUTLER_CURRENT_DIR", str(current)), \
                    patch.object(godot_steps, "detect_release_arch", return_value="amd64"), \
                    patch.object(godot_steps, "fetch_latest_butler_release", return_value=("v15.30.0", "", sha)), \
                    patch.object(godot_steps, "read_butler_state", return_value={"tag_name": "v15.30.0", "archive_sha256": sha}), \
                    patch.object(godot_steps, "run") as run:
                self.assertEqual(godot_steps.install_or_update_butler_release(), ("v15.30.0", False, sha))
            self.assertEqual(root.stat().st_mode & 0o777, 0o711)
            self.assertEqual(release.parent.stat().st_mode & 0o777, 0o711)
            self.assertEqual(release.stat().st_mode & 0o777, 0o755)
            self.assertEqual(run.call_count, 2)

    def test_butler_rerun_keeps_newer_release_and_rejects_damage_online_and_offline(self):
        with tempfile.TemporaryDirectory() as temporary_dir:
            root = Path(temporary_dir) / "butler"
            root.mkdir(mode=0o755)
            tag, digest = "v15.32.0", "a" * 64
            release = root / "releases" / f"{tag}-{digest[:12]}"
            release.parent.mkdir(mode=0o755)
            release.mkdir(mode=0o755)
            (root / "current").symlink_to(release)
            for name in ("butler", "7z.so", "libc7zip.so"):
                (release / name).write_bytes(name.encode())
                (release / name).chmod(0o755 if name == "butler" else 0o644)
            with (patch.object(godot_steps, "BUTLER_INSTALL_ROOT", str(root)),
                  patch.object(godot_steps, "BUTLER_RELEASES_DIR", str(release.parent)),
                  patch.object(godot_steps, "BUTLER_CURRENT_DIR", str(root / "current")),
                  patch.object(godot_steps, "BUTLER_STATE_FILE", str(root / "state.json")),
                  patch.object(godot_steps, "detect_release_arch", return_value="amd64"),
                  patch.object(godot_steps, "fetch_latest_butler_release") as fetch,
                  patch.object(godot_steps, "run") as run):
                godot_steps.write_butler_state(tag, digest, runtime_sha256=godot_steps._butler_runtime_hashes(str(release)))
                fetch.return_value = "v15.9.0", "", "b" * 64
                self.assertEqual(godot_steps.install_or_update_butler_release(), (tag, False, digest))
                self.assertEqual(run.call_count, 2)
                run.reset_mock()
                fetch.return_value = tag, "", "b" * 64
                with self.assertRaisesRegex(RuntimeError, "Publisher SHA-256 changed"):
                    godot_steps.install_or_update_butler_release()
                fetch.return_value = tag, "", digest
                (release / "7z.so").write_bytes(b"changed")
                with self.assertRaisesRegex(RuntimeError, "disagrees with saved state"):
                    godot_steps.install_or_update_butler_release()
                fetch.side_effect = godot_steps.GitHubReleaseUnavailable("outage")
                with self.assertRaises(godot_steps.GitHubReleaseUnavailable):
                    godot_steps.install_or_update_butler_release(allow_installed=True)
                run.assert_not_called()

    def test_pinned_steamcmd_bootstrap_extracts_expected_files(self):
        with tempfile.TemporaryDirectory() as temporary_dir:
            archive_path = os.path.join(temporary_dir, "steamcmd.tar.gz")
            with tarfile.open(archive_path, "w:gz") as archive:
                for member_name in godot_steps._STEAMCMD_BOOTSTRAP_FILES:
                    payload = member_name.encode()
                    member = tarfile.TarInfo(member_name)
                    member.size = len(payload)
                    archive.addfile(member, io.BytesIO(payload))
            with open(archive_path, "rb") as archive_file:
                archive_sha256 = hashlib.sha256(archive_file.read()).hexdigest()
            destination = os.path.join(temporary_dir, "destination")

            with patch.object(
                godot_steps,
                "STEAMCMD_BOOTSTRAP_SHA256",
                archive_sha256,
            ):
                godot_steps._extract_steamcmd_bootstrap(archive_path, destination)

            self.assertTrue(
                os.access(os.path.join(destination, "steamcmd.sh"), os.X_OK)
            )
            self.assertTrue(
                os.path.isfile(os.path.join(destination, "linux32", "steamcmd"))
            )

    def test_pinned_steamcmd_bootstrap_rejects_unexpected_members(self):
        with tempfile.TemporaryDirectory() as temporary_dir:
            archive_path = os.path.join(temporary_dir, "steamcmd.tar.gz")
            with tarfile.open(archive_path, "w:gz") as archive:
                for member_name in godot_steps._STEAMCMD_BOOTSTRAP_FILES:
                    payload = member_name.encode()
                    member = tarfile.TarInfo(member_name)
                    member.size = len(payload)
                    archive.addfile(member, io.BytesIO(payload))
                payload = b"unexpected"
                member = tarfile.TarInfo("unexpected")
                member.size = len(payload)
                archive.addfile(member, io.BytesIO(payload))
            with open(archive_path, "rb") as archive_file:
                archive_sha256 = hashlib.sha256(archive_file.read()).hexdigest()

            with patch.object(
                godot_steps,
                "STEAMCMD_BOOTSTRAP_SHA256",
                archive_sha256,
            ):
                with self.assertRaisesRegex(RuntimeError, "unexpected contents"):
                    godot_steps._extract_steamcmd_bootstrap(
                        archive_path,
                        os.path.join(temporary_dir, "destination"),
                    )

    def test_steamcmd_reinstalls_interrupted_bootstrap(self):
        with tempfile.TemporaryDirectory() as home:
            steam_dir = Path(home) / ".local/share/basaltwater/steamcmd"
            (steam_dir / "linux32").mkdir(parents=True)
            (steam_dir / "steamcmd.sh").touch()
            (steam_dir / "linux32/steamcmd").touch()
            with patch.object(godot_steps, "detect_release_arch", return_value="amd64"), \
                    patch.object(godot_steps, "get_user_home", return_value=home), \
                    patch.object(godot_steps, "run") as download, \
                    patch.object(godot_steps, "_extract_steamcmd_bootstrap") as extract, \
                    patch.object(godot_steps, "_run_as_login_user", return_value=SimpleNamespace(returncode=0)):
                self.assertTrue(godot_steps.install_or_update_steamcmd("publisher"))
            download.assert_called_once()
            extract.assert_called_once()

    def test_steamcmd_setup_replaces_legacy_link_and_checks_launcher(self):
        with tempfile.TemporaryDirectory(prefix="publishing home ") as home:
            root = Path(home)
            launcher = root / ".local/bin/steamcmd"
            launcher.parent.mkdir(parents=True)
            installation = root / ".local/share/basaltwater/steamcmd"
            for entry in godot_steps._STEAMCMD_BOOTSTRAP_FILES:
                target = installation / entry
                target.parent.mkdir(parents=True, exist_ok=True)
                target.touch()
            script = installation / "steamcmd.sh"
            script.write_text('#!/bin/sh\n[ "$0" = ' + shlex.quote(str(script)) + ' ] && [ "$1" = +quit ]\n')
            script.chmod(0o755)
            launcher.symlink_to(script)

            def run_locally(username, home, command, **kwargs):
                return subprocess.run(["bash", "-c", command], env={**os.environ, "HOME": home},
                                      capture_output=True, text=True)

            with patch.object(godot_steps, "detect_release_arch", return_value="amd64"), \
                    patch.object(godot_steps, "get_user_home", return_value=home), \
                    patch.object(godot_steps, "_run_as_login_user", side_effect=run_locally) as run:
                self.assertFalse(godot_steps.install_or_update_steamcmd("publisher"))
            self.assertFalse(launcher.is_symlink())
            self.assertTrue(os.access(launcher, os.X_OK))
            self.assertEqual(run.call_args.args[2], f"umask 077 && {shlex.quote(str(launcher))} +quit")

    @patch("common.godot_steps.configure_maintenance_timer", return_value=True)
    def test_auto_update_timer_tracks_non_apt_release(self, mock_configure):
        config = SetupConfig(host="host", username="agent", system_type="agent_vm")
        godot_steps.configure_auto_update_godot(config)
        mock_configure.assert_called_once_with(
            service_name="auto-update-godot",
            service_desc="Auto-update Godot Engine",
            timer_desc="Auto-update Godot Engine weekly",
            script_path="/opt/basaltwater/common/service_tools/auto_update_godot.py",
            schedule="Sun *-*-* 06:30:00",
            randomized_delay="2h",
            check_path="/usr/local/bin/godot",
            check_name="Godot",
            purpose="auto-update",
        )

    @patch("common.godot_steps.os.path.islink", return_value=False)
    @patch("common.godot_steps.run")
    def test_systemwide_links_make_godot_available_to_agent_users(self, mock_run, _mock_islink):
        godot_steps._install_godot_links("/opt/godot/releases/4.7.2-stable-digest")
        self.assertEqual(
            mock_run.call_args_list,
            [
                call(
                    "ln -sfn /opt/godot/releases/4.7.2-stable-digest /opt/godot/current",
                    check=True,
                ),
                call(
                    "ln -sfn /opt/godot/current/godot /usr/local/bin/godot",
                    check=True,
                ),
                call(
                    "ln -sfn /opt/godot/current/godot /usr/local/bin/godot4",
                    check=True,
                ),
            ],
        )

    def test_matching_godot_links_and_web_templates_skip_noop_work(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            release_dir = root / "releases/4.7.2-stable-digest"
            release_dir.mkdir(parents=True)
            current = root / "current"
            bin_link = root / "godot"
            bin4_link = root / "godot4"
            current.symlink_to(release_dir)
            bin_link.symlink_to(f"{current}/godot")
            bin4_link.symlink_to(f"{current}/godot")
            with (
                patch.multiple(
                    godot_steps,
                    GODOT_CURRENT_DIR=str(current),
                    GODOT_BINARY_LINK=str(bin_link),
                    GODOT4_BINARY_LINK=str(bin4_link),
                ),
                patch.object(godot_steps, "run") as mock_run,
            ):
                godot_steps._install_godot_links(str(release_dir))
            mock_run.assert_not_called()

            home = root / "home"
            dest = home / ".local/share/godot/export_templates/4.7.2.stable"
            dest.mkdir(parents=True)
            for name in ("version.txt", *godot_steps._GODOT_WEB_TEMPLATE_FILES):
                (release_dir / name).write_bytes(b"template-" + name.encode("ascii"))
                (dest / name).write_bytes(b"template-" + name.encode("ascii"))
            with (
                patch.object(godot_steps, "get_user_home", return_value=str(home)),
                patch.object(godot_steps, "_run_as_login_user") as login_run,
            ):
                changed = godot_steps._install_web_templates_for_user(
                    "agent", "4.7.2.stable", str(release_dir)
                )
            self.assertFalse(changed)
            login_run.assert_not_called()

    def test_missing_state_reverifies_matching_active_release(self):
        with tempfile.TemporaryDirectory() as temporary_dir:
            releases_dir = os.path.join(temporary_dir, "releases")
            current_dir = os.path.join(temporary_dir, "current")
            release_dir = os.path.join(
                releases_dir,
                f"4.7.2-stable-{'a' * 12}",
            )
            os.makedirs(current_dir)
            current_binary = os.path.join(current_dir, "godot")
            with open(current_binary, "wb") as binary_file:
                binary_file.write(b"previously installed")

            with (
                patch.object(godot_steps, "GODOT_RELEASES_DIR", releases_dir),
                patch.object(godot_steps, "GODOT_CURRENT_DIR", current_dir),
                patch.object(godot_steps, "detect_release_arch", return_value="amd64"),
                patch.object(
                    godot_steps,
                    "fetch_latest_godot_release",
                    return_value=(
                        "4.7.2-stable",
                        "https://example.test/godot.zip",
                        "a" * 64,
                    ),
                ),
                patch.object(godot_steps, "read_godot_state", return_value={}),
                patch.object(
                    godot_steps,
                    "_managed_current_release",
                    return_value=os.path.realpath(release_dir),
                ),
                patch.object(
                    godot_steps,
                    "_extract_verified_binary",
                    return_value=current_binary,
                ) as extract_binary,
                patch.object(godot_steps, "_install_godot_links"),
                patch.object(godot_steps, "_install_godot_desktop_entry"),
                patch.object(godot_steps, "write_godot_state") as write_state,
                patch.object(godot_steps, "run"),
            ):
                result = godot_steps.install_or_update_godot_release()

            self.assertEqual(result, ("4.7.2-stable", True, "a" * 64))
            extract_binary.assert_called_once()
            write_state.assert_called_once_with("4.7.2-stable", "a" * 64)


class TestGodotAutoUpdater(unittest.TestCase):
    def setUp(self):
        publishing_update = patch.object(auto_update_godot, "update_registered_publishing_tools", return_value=False)
        publishing_update.start()
        self.addCleanup(publishing_update.stop)

    def test_engine_and_multiple_users_share_one_anonymous_lookup_per_timer_run(self):
        from lib.release_management import fetch_github_releases

        def engine():
            fetch_github_releases("godotengine/godot")
            return "4.7-stable", False, "a" * 64

        def bundles(**kwargs):
            for _ in range(2):
                fetch_github_releases("godotengine/godot")
            return False

        with (patch.object(auto_update_godot, "load_notification_configs_from_state", return_value=[]),
              patch.object(auto_update_godot.os.path, "exists", return_value=True),
              patch.object(auto_update_godot, "install_or_update_godot_release", side_effect=engine),
              patch.object(auto_update_godot, "update_registered_godot_bundles", side_effect=bundles),
              patch("lib.release_management.run", return_value=SimpleNamespace(
                  returncode=0, stderr="200:::", stdout="[]")) as lookup):
            self.assertEqual(auto_update_godot.main(), 0)
            self.assertEqual(auto_update_godot.main(), 0)
        self.assertEqual(lookup.call_count, 2)

    @patch(
        "common.service_tools.auto_update_godot.update_registered_godot_bundles",
        return_value=False,
    )
    @patch("common.service_tools.auto_update_godot.send_notification_safe")
    @patch("common.service_tools.auto_update_godot.log_event")
    @patch(
        "common.service_tools.auto_update_godot.load_notification_configs_from_state",
        return_value=[],
    )
    @patch("common.service_tools.auto_update_godot.os.path.exists", return_value=True)
    @patch(
        "common.service_tools.auto_update_godot.install_or_update_godot_release",
        return_value=("4.7.2-stable", True, "a" * 64),
    )
    def test_successful_update_notifies(
        self,
        _install_release,
        _exists,
        _load_notifications,
        _log_event,
        mock_notify,
        _update_bundles,
    ):
        self.assertEqual(auto_update_godot.main(), 0)
        self.assertEqual(mock_notify.call_args.kwargs["status"], "good")

    @patch(
        "common.service_tools.auto_update_godot.update_registered_godot_bundles",
        return_value=True,
    )
    @patch("common.service_tools.auto_update_godot.send_notification_safe")
    @patch("common.service_tools.auto_update_godot.log_event")
    @patch(
        "common.service_tools.auto_update_godot.load_notification_configs_from_state",
        return_value=[],
    )
    @patch("common.service_tools.auto_update_godot.os.path.exists", return_value=True)
    @patch(
        "common.service_tools.auto_update_godot.install_or_update_godot_release",
        return_value=("4.7.2-stable", False, "a" * 64),
    )
    def test_bundle_only_update_notifies(
        self,
        _install_release,
        _exists,
        _load_notifications,
        _log_event,
        mock_notify,
        _update_bundles,
    ):
        self.assertEqual(auto_update_godot.main(), 0)
        self.assertEqual(mock_notify.call_args.kwargs["status"], "good")

    @patch("common.service_tools.auto_update_godot.send_notification_safe")
    @patch("common.service_tools.auto_update_godot.log_event")
    @patch(
        "common.service_tools.auto_update_godot.load_notification_configs_from_state",
        return_value=["notification"],
    )
    @patch("common.service_tools.auto_update_godot.os.path.exists", return_value=True)
    @patch(
        "common.service_tools.auto_update_godot.install_or_update_godot_release",
        side_effect=RuntimeError("download failed"),
    )
    def test_failed_update_notifies_and_returns_failure(
        self,
        _install_release,
        _exists,
        _load_notifications,
        _log_event,
        mock_notify,
    ):
        self.assertEqual(auto_update_godot.main(), 1)
        self.assertEqual(mock_notify.call_args.kwargs["status"], "error")


if __name__ == "__main__":
    unittest.main()

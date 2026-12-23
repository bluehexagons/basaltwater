"""Install, repair, update and roll forward the official Blender release."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager, redirect_stdout
import hashlib
import io
import os
from pathlib import Path
import re
import tarfile
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from common.service_tools import auto_update_blender
from desktop import blender_steps
from lib.config import SetupConfig
from lib.setup_rules.desktop import validate_blender_profile
from plugins.common import extend_package_steps


def _listing(*names: str) -> str:
    return "".join(f'<a href="{name}">{name}</a> 08-Dec-2026 10:06\n' for name in names)


def _files(version: str) -> tuple[str, ...]:
    return (f"blender-{version}-linux-x64.tar.xz", f"blender-{version}.sha256")


def _config(**values: object) -> SetupConfig:
    return SetupConfig(host="vm", username="agent", system_type="agent_vm", install_blender=True, **values)


class LatestReleaseTests(unittest.TestCase):
    def latest(self, pages: dict[str, str]) -> str:
        base = blender_steps.BLENDER_RELEASE_URL
        with patch.object(blender_steps, "_fetch_index", side_effect=lambda url: pages[url.removeprefix(base)]):
            return blender_steps.latest_blender_release()

    def test_versions_sort_by_number_and_ignore_prereleases_and_other_platforms(self) -> None:
        self.assertEqual(self.latest({
            "/": _listing("../", "Blender4.5/", "Blender5.9/", "Blender5.10/", "BlenderBenchmark2.0/", "yafray.0.0.7/"),
            "/Blender5.10/": _listing(
                *_files("5.10.2"), *_files("5.10.10"), "blender-5.10.11-windows-x64.zip", "blender-5.10.11.sha256",
                "blender-5.10.12rc1-linux-x64.tar.xz",
            ),
        }), "5.10.10")

    def test_incomplete_uploads_fall_back_to_the_newest_complete_release(self) -> None:
        self.assertEqual(self.latest({
            "/": _listing("Blender5.3/", "Blender5.4/"),
            "/Blender5.4/": _listing("blender-5.4.0-linux-x64.tar.xz"),
            "/Blender5.3/": _listing(*_files("5.3.1"), "blender-5.3.2-linux-x64.tar.xz"),
        }), "5.3.1")

    def test_an_unrecognized_index_fails(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "no stable Linux"):
            self.latest({"/": "<html>Maintenance</html>"})


class BlenderReleaseTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = temporary / "opt/blender"
        self.command = temporary / "bin/blender"
        self.command.parent.mkdir()
        self.published = "5.3.1"
        self.archives: dict[str, bytes] = {}
        self.digests: dict[str, str] = {}
        self.downloads: list[str] = []
        self.broken: set[str] = set()
        self.output = self.enterContext(redirect_stdout(io.StringIO()))
        for name, value in (("BLENDER_ROOT", str(self.root)), ("BLENDER_BINARY_LINK", str(self.command)),
                            ("BLENDER_DESKTOP_FILE", str(temporary / "applications/blender.desktop"))):
            self.enterContext(patch.object(blender_steps, name, value))
        self.enterContext(patch.object(blender_steps.os, "geteuid", return_value=0))
        self.enterContext(patch.object(blender_steps.platform, "machine", return_value="x86_64"))
        self.enterContext(patch.object(blender_steps, "require_root_owned"))
        self.enterContext(patch.object(blender_steps, "directory_fd", side_effect=self.directory))
        self.enterContext(patch.object(blender_steps, "get_free_disk_mb", return_value=10_000))
        self.enterContext(patch.object(blender_steps.shutil, "which", return_value=None))
        self.enterContext(patch.object(blender_steps, "latest_blender_release", side_effect=lambda: self.published))
        self.enterContext(patch.object(blender_steps, "download_release_file", side_effect=self.download))
        self.run = self.enterContext(patch.object(blender_steps, "run", side_effect=self.execute))

    @contextmanager
    def directory(self, path: str, **_options: object) -> Iterator[None]:
        """Create the directory as this account, which cannot own files as root."""
        Path(path).mkdir(parents=True, exist_ok=True)
        yield

    def download(self, url: str, path: Path, **_options: object) -> None:
        version = re.search(r"blender-([0-9.]+[0-9])", url)[1]
        self.assertTrue(url.startswith(
            f"{blender_steps.BLENDER_RELEASE_URL}/Blender{version.rpartition('.')[0]}/blender-{version}"))
        name = f"blender-{version}-linux-x64"
        if version not in self.archives:
            content = io.BytesIO()
            with tarfile.open(fileobj=content, mode="w:xz") as archive:
                member = tarfile.TarInfo(f"{name}/blender")
                member.size, member.mode = len(version), 0o755
                archive.addfile(member, io.BytesIO(version.encode()))
            self.archives[version] = content.getvalue()
        if url.endswith(".sha256"):
            digest = self.digests.get(version, hashlib.sha256(self.archives[version]).hexdigest())
            path.write_text(f"{'0' * 64}  blender-{version}-windows-x64.zip\n{digest}  {name}.tar.xz\n")
        else:
            self.downloads.append(version)
            path.write_bytes(self.archives[version])

    def execute(self, command: list[str], **_options: object) -> SimpleNamespace:
        self.assertEqual(command[1:], ["--version"])
        version = Path(command[0]).read_text()
        if version in self.broken:
            raise RuntimeError("missing shared library")
        return SimpleNamespace(stdout=f"Blender {version}{' LTS' if version.startswith('5.2') else ''}\n\tbuild date\n")

    def update(self, version: str | None = None, **options: bool) -> tuple[str, bool]:
        self.published = version or self.published
        return blender_steps.install_or_update_blender_release(**options)

    def installed(self) -> list[str]:
        return sorted(path.name for path in (self.root / "releases").iterdir())

    def assert_no_leftovers(self) -> None:
        self.assertEqual(sorted(path.name for path in self.root.iterdir()), ["current", "releases"])

    def test_install_then_rerun_downloads_once_and_provides_the_command(self) -> None:
        self.assertEqual(self.update(), ("5.3.1", True))
        self.assertEqual(self.command.read_text(), "5.3.1")
        entry = Path(blender_steps.BLENDER_DESKTOP_FILE).read_text()
        self.assertIn("MimeType=application/x-blender;", entry)
        self.assertEqual(self.update(), ("5.3.1", False))
        self.assertEqual(self.downloads, ["5.3.1"])
        self.assert_no_leftovers()

    def test_updates_keep_only_the_previous_release(self) -> None:
        for version in ("5.2.6", "5.3.1", "5.10.0"):
            self.assertEqual(self.update(version), (version, True))
        self.assertEqual(self.installed(), ["5.10.0", "5.3.1"])
        self.assertEqual(self.command.read_text(), "5.10.0")

    def test_a_running_release_is_not_removed(self) -> None:
        self.update("5.2.6")
        self.update("5.3.0")
        running = {f"{self.root}/releases/5.2.6/blender"}
        with patch.object(blender_steps, "_running_executables", return_value=running):
            self.update("5.3.1")
        self.assertEqual(self.installed(), ["5.2.6", "5.3.0", "5.3.1"])
        self.update()
        self.assertEqual(self.installed(), ["5.3.0", "5.3.1"])

    def test_a_failed_checksum_or_start_leaves_the_active_release(self) -> None:
        self.update("5.3.0")
        for failure, message in (("checksum", "checksum"), ("start", "shared library")):
            with self.subTest(failure=failure):
                self.digests = {"5.3.1": "0" * 64} if failure == "checksum" else {}
                self.broken = {"5.3.1"} if failure == "start" else set()
                with self.assertRaisesRegex(RuntimeError, message):
                    self.update("5.3.1")
                self.assertEqual(self.command.read_text(), "5.3.0")
                self.assertEqual(self.installed(), ["5.3.0"])
                self.assert_no_leftovers()

    def test_a_damaged_release_is_downloaded_again(self) -> None:
        self.update()
        (self.root / "releases/5.3.1/blender").write_text("damaged")
        self.assertEqual(self.update(), ("5.3.1", True))
        self.assertEqual(self.command.read_text(), "5.3.1")
        self.assertEqual(self.downloads, ["5.3.1", "5.3.1"])

    def test_an_interrupted_run_is_cleaned_up_and_finished(self) -> None:
        self.update("5.3.0")
        (self.root / ".stage-killed").mkdir()
        (self.root / ".stage-killed/partial.tar.xz").write_bytes(b"partial")
        ready = self.root / "releases/5.3.1"
        ready.mkdir()
        (ready / "blender").write_text("5.3.1")
        self.assertEqual(self.update("5.3.1"), ("5.3.1", True))
        self.assertEqual(self.downloads, ["5.3.0"])
        self.assert_no_leftovers()

    def test_an_older_published_release_never_downgrades(self) -> None:
        self.update("5.3.1")
        self.assertEqual(self.update("5.3.0"), ("5.3.1", False))
        self.assertEqual(self.installed(), ["5.3.1"])

    def test_setup_keeps_a_working_release_when_the_lookup_fails(self) -> None:
        self.update()
        with patch.object(blender_steps, "latest_blender_release", side_effect=RuntimeError("offline")):
            self.assertEqual(self.update(allow_installed=True), ("5.3.1", False))
            with self.assertRaisesRegex(RuntimeError, "offline"):
                self.update()
            self.broken = {"5.3.1"}
            with self.assertRaisesRegex(RuntimeError, "offline"):
                self.update(allow_installed=True)

    def test_low_disk_space_stops_before_the_download(self) -> None:
        with patch.object(blender_steps, "get_free_disk_mb", return_value=900), \
                self.assertRaisesRegex(RuntimeError, "900 MB"):
            self.update()
        self.assertEqual(self.downloads, [])

    def test_unmanaged_commands_and_release_links_are_preserved(self) -> None:
        self.command.write_text("personal build")
        with self.assertRaisesRegex(RuntimeError, "not installed by Basaltwater"):
            self.update()
        self.assertEqual(self.command.read_text(), "personal build")
        self.command.unlink()
        (self.root / "current").symlink_to("/srv/blender")
        with self.assertRaisesRegex(RuntimeError, "outside the managed"):
            self.update()
        self.assertEqual(os.readlink(self.root / "current"), "/srv/blender")
        self.assertEqual(self.downloads, [])

    def test_other_architectures_and_unprivileged_users_change_nothing(self) -> None:
        with patch.object(blender_steps.platform, "machine", return_value="aarch64"):
            with self.assertRaisesRegex(RuntimeError, "x86_64 only"):
                self.update()
            for step in (blender_steps.preflight_blender, blender_steps.install_blender):
                with self.assertRaisesRegex(RuntimeError, "x86_64 only"):
                    step(_config())
        with patch.object(blender_steps.os, "geteuid", return_value=1000), \
                self.assertRaisesRegex(RuntimeError, "requires root"):
            self.update()
        self.assertFalse(self.root.exists())
        self.run.assert_not_called()


class BlenderPlanTests(unittest.TestCase):
    def test_support_is_checked_before_any_other_step(self) -> None:
        steps = [("Updating packages", lambda config: None)]
        extend_package_steps(_config(), steps)
        names = [name for name, _function in steps]
        self.assertIs(steps[0][1], blender_steps.preflight_blender)
        self.assertEqual(names[1], "Updating packages")
        self.assertLess(names.index("Installing Blender (latest stable)"), names.index("Configuring Blender auto-update"))

    def test_profiles_without_blender_refuse_it_and_can_clear_a_saved_selection(self) -> None:
        for profile, machine in (("server_wsl", "wsl"), ("server_proxmox", "hardware")):
            with self.subTest(profile=profile):
                config = SetupConfig(host="localhost", username="agent", system_type=profile,
                                     machine_type=machine, install_blender=True)
                saved = SetupConfig.from_dict(config.host, profile, config.to_dict())
                with self.assertRaisesRegex(ValueError, rf"{profile}.*--no-blender"):
                    validate_blender_profile(saved)
                saved.install_blender = False
                validate_blender_profile(saved)


class BlenderSetupTests(unittest.TestCase):
    def setUp(self) -> None:
        self.output = self.enterContext(redirect_stdout(io.StringIO()))
        self.enterContext(patch.object(blender_steps, "_require_supported_platform"))
        self.enterContext(patch.object(blender_steps, "_require_available_command"))

    def commands(self, *, installed: bool, returncode: int = 0, **config: object) -> list[list[str]]:
        with patch.object(blender_steps, "run", return_value=SimpleNamespace(returncode=returncode)) as run, \
                patch.object(blender_steps, "is_package_installed", return_value=installed), \
                patch.object(blender_steps, "install_or_update_blender_release") as update:
            blender_steps.install_blender(_config(**config))
        update.assert_called_once_with(allow_installed=True)
        return [call.args[0] for call in run.call_args_list]

    def test_the_debian_package_is_retired_after_the_new_release_works(self) -> None:
        install, remove = self.commands(installed=True)
        self.assertEqual(install[:1], ["apt-get"])
        self.assertIn("libegl1", install)
        self.assertNotIn("blender", install)
        self.assertEqual(remove, ["dpkg", "--remove", "blender", "blender-data"])
        self.assertEqual(len(self.commands(installed=False)), 1)

    def test_an_explicit_or_required_debian_package_is_kept(self) -> None:
        self.assertEqual(len(self.commands(installed=True, apt_packages=["blender"])), 1)
        self.commands(installed=True, returncode=1)
        self.assertIn("still installed", self.output.getvalue())

    def test_a_failed_release_leaves_the_debian_package(self) -> None:
        with patch.object(blender_steps, "run") as run, \
                patch.object(blender_steps, "is_package_installed", return_value=True), \
                patch.object(blender_steps, "install_or_update_blender_release", side_effect=RuntimeError("checksum")), \
                self.assertRaisesRegex(RuntimeError, "checksum"):
            blender_steps.install_blender(_config())
        run.assert_called_once()

    def test_dry_run_changes_nothing(self) -> None:
        with patch.object(blender_steps, "is_dry_run", return_value=True), \
                patch.object(blender_steps, "run") as run:
            blender_steps.install_blender(_config())
        run.assert_not_called()


class BlenderUpdateServiceTests(unittest.TestCase):
    def main(self, *, active: str | None = "5.3.0", **update: object) -> tuple[int, list[str], int]:
        with patch.object(auto_update_blender, "load_notification_configs_from_state", return_value=[]), \
                patch.object(auto_update_blender, "log_event"), \
                patch.object(auto_update_blender, "active_blender_release", return_value=active), \
                patch.object(auto_update_blender, "install_or_update_blender_release", **update) as install, \
                patch.object(auto_update_blender, "send_notification_safe") as send:
            code = auto_update_blender.main()
        return code, [call.kwargs["status"] for call in send.call_args_list], install.call_count

    def test_only_changes_and_failures_notify(self) -> None:
        self.assertEqual(self.main(return_value=("5.3.1", True)), (0, ["good"], 1))
        self.assertEqual(self.main(return_value=("5.3.1", False)), (0, [], 1))
        self.assertEqual(self.main(side_effect=RuntimeError("offline")), (1, ["error"], 1))
        self.assertEqual(self.main(active=None), (0, [], 0))


if __name__ == "__main__":
    unittest.main()

"""Tests for Debian APT source detection and offline-install repair."""

from __future__ import annotations

import os
import shutil
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from lib.apt_sources import (
    AptSourceEntry,
    MANAGED_SOURCE_FILENAME,
    configure_xrdp_backports,
    debian_security_source,
    ensure_debian_package_sources,
    inspect_apt_sources,
    parse_apt_sources,
    _disable_stale_official_sources,
)


class TestAptSources(unittest.TestCase):
    def test_security_source_only_uses_current_signed_debian_security_suite(self):
        entries = (
            AptSourceEntry("/fixture/base", "https://deb.debian.org/debian",
                           "trixie", ("main", "non-free-firmware")),
            AptSourceEntry("/fixture/aux", "https://packages.example/repo",
                           "stable", ("auxiliary",)),
        )
        with patch("lib.apt_sources.read_os_release", return_value={"ID": "debian", "VERSION_CODENAME": "trixie"}), \
                patch("lib.apt_sources._find_debian_archive_keyring", return_value="/fixture/archive.pgp"), \
                patch("lib.apt_sources.parse_apt_sources", return_value=entries):
            self.assertEqual(
                debian_security_source(),
                "Types: deb\nURIs: https://security.debian.org/debian-security\n"
                "Suites: trixie-security\nComponents: main non-free-firmware\n"
                "Signed-By: /fixture/archive.pgp\nCheck-Valid-Until: yes\nCheck-Date: yes\n",
            )

    def test_component_case_does_not_cover_main_or_poison_managed_repair(self):
        for filename, content in (
            (
                "debian.list",
                "deb https://deb.debian.org/debian trixie MAIN\n"
                "deb https://security.debian.org/debian-security trixie-security MAIN\n",
            ),
            (
                "debian.sources",
                "Types: deb\nURIs: https://deb.debian.org/debian\n"
                "Suites: trixie\nComponents: MAIN\n\n"
                "Types: deb\nURIs: https://security.debian.org/debian-security\n"
                "Suites: trixie-security\nComponents: MAIN\n",
            ),
        ):
            with self.subTest(filename=filename), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                apt = root / "apt"
                sources = apt / "sources.list.d"
                sources.mkdir(parents=True)
                (sources / filename).write_text(content)
                release = root / "os-release"
                release.write_text("ID=debian\nVERSION_CODENAME=trixie\n")
                before = inspect_apt_sources("trixie", str(apt))
                self.assertFalse(before.has_official_base)
                self.assertFalse(before.has_official_security)
                with patch("lib.apt_sources._find_debian_archive_keyring", return_value=str(root / "keyring")):
                    status = ensure_debian_package_sources(str(apt), str(release))
                    self.assertTrue(status.has_official_base)
                    self.assertTrue(status.has_official_security)
                    managed = sources / MANAGED_SOURCE_FILENAME
                    self.assertIn("Components: main MAIN", managed.read_text())
                    managed_before = managed.read_bytes()
                    ensure_debian_package_sources(str(apt), str(release))
                    self.assertEqual(managed.read_bytes(), managed_before)

    def test_source_only_cdrom_cleanup_preserves_other_stanzas(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            apt = root / "apt"
            sources = apt / "sources.list.d"
            sources.mkdir(parents=True)
            source = sources / "mixed.sources"
            retained = (
                "Types: deb-src\nURIs: cdrom:[Disabled]/\nSuites: trixie\n"
                "Components: main\nEnabled: no\n\n"
                "Types: deb\nURIs: https://packages.example.test/repo\nSuites: stable\nComponents: main\n"
            )
            original = (
                "Types: deb-src\nURIs: cdrom:[Disc]/\nSuites: trixie\nComponents: main\n\n"
                + retained
            )
            source.write_text(original)
            release = root / "os-release"
            release.write_text("ID=debian\nVERSION_CODENAME=trixie\n")
            with patch("lib.apt_sources._find_debian_archive_keyring", return_value=str(root / "keyring")):
                ensure_debian_package_sources(str(apt), str(release))
            self.assertIn("# Disabled by basaltwater: Types: deb-src", source.read_text())
            self.assertIn(retained, source.read_text())
            self.assertEqual(Path(str(source) + ".basaltwater.bak").read_text(), original)

    def test_disabled_and_ignored_source_parts_are_left_out_of_repair(self):
        with tempfile.TemporaryDirectory() as directory:
            apt = Path(directory)
            sources = apt / "sources.list.d"
            sources.mkdir()
            contents = {
                ".offline.sources": (
                    "Types: deb\nURIs: cdrom:[Offline]/\nSuites: trixie\nComponents: main\n"
                ),
                "debian old.list": "deb https://deb.debian.org/debian trixie main\n",
                "débian.list": "deb https://deb.debian.org/debian bookworm main\n",
                "debian-security.sources": (
                    "Types: deb\nURIs: https://security.debian.org/debian-security\n"
                    "Suites: trixie-security\nComponents: main\nEnabled: FALSE\n\n"
                    "Types: deb-src\nURIs: cdrom:[Offline]/\nSuites: trixie\nComponents: main\nEnabled: 0\n"
                ),
            }
            for name, content in contents.items():
                (sources / name).write_text(content)
            self.assertEqual(parse_apt_sources(directory), ())
            release = apt / "os-release"
            release.write_text("ID=debian\nVERSION_CODENAME=trixie\n")
            with patch("lib.apt_sources._find_debian_archive_keyring", return_value=str(apt / "keyring")):
                status = ensure_debian_package_sources(directory, str(release))
            self.assertTrue(status.has_official_base and status.has_official_security)
            managed = sources / MANAGED_SOURCE_FILENAME
            self.assertEqual({Path(entry.path) for entry in status.entries}, {managed})
            self.assertEqual({path.name: path.read_text() for path in sources.iterdir() if path != managed}, contents)

    def test_deb822_enabled_uses_the_whole_value_and_defaults_to_true(self):
        with tempfile.TemporaryDirectory() as directory:
            sources = Path(directory) / "sources.list.d"
            sources.mkdir()
            source = sources / "debian.sources"
            base = "Types: deb\nURIs: https://deb.debian.org/debian\nSuites: trixie\nComponents: main\n"
            for value, active in (
                ("no", False), ("false", False), ("WITHOUT", False), ("off", False),
                ("disable", False), ("0", False), ("-00", False), ("0x0", False),
                ("", True), ("no extra", True), ("yes", True),
            ):
                with self.subTest(value=value):
                    source.write_text(base + f"Enabled: {value}\n")
                    self.assertEqual(inspect_apt_sources("trixie", directory).has_official_base, active)

    def test_retires_pinned_desktop_sid_source(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "sources.list.d/basaltwater-sid.sources"
            pin = root / "preferences.d/basaltwater-sid.pref"
            source.parent.mkdir()
            pin.parent.mkdir()
            pin.write_text("Package: *\nPin: release n=sid\nPin-Priority: 50\n")
            original = ("Types: deb\nURIs: https://deb.debian.org/debian\nSuites: sid\n"
                        "Components: main\nSigned-By: /usr/share/keyrings/debian-archive-keyring.gpg\n")
            source.write_text(original)
            self.assertEqual(_disable_stale_official_sources(directory, "trixie"), [str(source)])
            self.assertEqual(source.with_suffix(".sources.basaltwater.bak").read_text(), original)
            self.assertEqual(_disable_stale_official_sources(directory, "trixie"), [])
            self.assertFalse(parse_apt_sources(directory))

    def test_xrdp_backports_reuses_existing_source_and_pins_only_desktop_packages(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "sources.list.d/debian.sources"
            source.parent.mkdir()
            contents = ("Types: deb\nURIs: https://deb.debian.org/debian\n"
                        "Suites: trixie trixie-backports\nComponents: main\n")
            source.write_text(contents)
            self.assertTrue(configure_xrdp_backports(directory))
            self.assertFalse(configure_xrdp_backports(directory))
            self.assertEqual(list(source.parent.iterdir()), [source])
            self.assertEqual(source.read_text(), contents)
            self.assertEqual(
                (root / "preferences.d/basaltwater-xrdp.pref").read_text(),
                "Package: xrdp xorgxrdp\nPin: release o=Debian Backports,n=trixie-backports\nPin-Priority: 991\n",
            )

    @patch("lib.apt_sources._find_debian_archive_keyring", return_value="/fixture/archive.pgp")
    def test_xrdp_backports_adds_signed_source_when_missing(self, _keyring):
        with tempfile.TemporaryDirectory() as directory:
            self.assertTrue(configure_xrdp_backports(directory))
            self.assertFalse(configure_xrdp_backports(directory))
            source = Path(directory, "sources.list.d/basaltwater-xrdp.sources")
            self.assertIn("Signed-By: /fixture/archive.pgp\n", source.read_text())
            self.assertEqual([entry.suite for entry in parse_apt_sources(directory)], ["trixie-backports"])

    def _layout(self, *, os_release: str, sources_list: str = "") -> tuple[str, str]:
        root = tempfile.mkdtemp()
        apt_dir = os.path.join(root, "etc", "apt")
        os.makedirs(os.path.join(apt_dir, "sources.list.d"))
        os.makedirs(os.path.join(root, "usr", "share", "keyrings"))
        release_path = os.path.join(root, "etc", "os-release")
        os.makedirs(os.path.dirname(release_path), exist_ok=True)
        with open(release_path, "w", encoding="utf-8") as file_obj:
            file_obj.write(os_release)
        if sources_list:
            with open(os.path.join(apt_dir, "sources.list"), "w", encoding="utf-8") as file_obj:
                file_obj.write(sources_list)
        return root, apt_dir

    def test_repairs_cdrom_only_classic_sources(self):
        root, apt_dir = self._layout(
            os_release="ID=debian\nVERSION_CODENAME=trixie\n",
            sources_list="deb cdrom:[Debian GNU/Linux 13.0.0 _Trixie_ - Official amd64 DVD]/ trixie main\n",
        )
        try:
            import lib.apt_sources as apt_sources

            keyring = os.path.join(root, "usr", "share", "keyrings", "debian-archive-keyring.gpg")
            with open(keyring, "wb") as file_obj:
                file_obj.write(b"test keyring")
            original_keyring = apt_sources.DEBIAN_ARCHIVE_KEYRING
            apt_sources.DEBIAN_ARCHIVE_KEYRING = keyring
            try:
                status = ensure_debian_package_sources(apt_dir, os.path.join(root, "etc", "os-release"))
            finally:
                apt_sources.DEBIAN_ARCHIVE_KEYRING = original_keyring

            self.assertIsNotNone(status)
            assert status is not None
            self.assertTrue(status.has_official_base)
            self.assertTrue(status.has_official_security)
            self.assertFalse(status.cdrom_sources)
            with open(os.path.join(apt_dir, "sources.list"), encoding="utf-8") as file_obj:
                self.assertTrue(file_obj.read().startswith("# Disabled by basaltwater:"))
            managed_path = os.path.join(apt_dir, "sources.list.d", MANAGED_SOURCE_FILENAME)
            self.assertTrue(os.path.isfile(managed_path))
            self.assertTrue(os.path.isfile(os.path.join(apt_dir, "sources.list.basaltwater.bak")))
            self.assertEqual(len(parse_apt_sources(apt_dir)), 3)
        finally:
            shutil.rmtree(root)

    def test_accepts_existing_official_deb822_sources_and_disables_cdrom_stanza(self):
        root, apt_dir = self._layout(
            os_release="ID=debian\nVERSION_CODENAME=trixie\n",
        )
        try:
            import lib.apt_sources as apt_sources

            keyring = os.path.join(root, "usr", "share", "keyrings", "debian-archive-keyring.gpg")
            with open(keyring, "wb") as file_obj:
                file_obj.write(b"test keyring")
            sources_path = os.path.join(apt_dir, "sources.list.d", "debian.sources")
            with open(sources_path, "w", encoding="utf-8") as file_obj:
                file_obj.write(
                    "Types: deb\nURIs: cdrom:[Debian]/\nSuites: trixie\n"
                    "Components: main\n\n"
                    "Types: deb\nURIs: http://deb.debian.org/debian\n"
                    "Suites: trixie trixie-updates\nComponents: main\n\n"
                    "Types: deb\nURIs: http://security.debian.org\n"
                    "Suites: trixie-security\nComponents: main\n"
                )
            original_keyring = apt_sources.DEBIAN_ARCHIVE_KEYRING
            apt_sources.DEBIAN_ARCHIVE_KEYRING = keyring
            try:
                status = ensure_debian_package_sources(apt_dir, os.path.join(root, "etc", "os-release"))
            finally:
                apt_sources.DEBIAN_ARCHIVE_KEYRING = original_keyring

            self.assertIsNotNone(status)
            assert status is not None
            self.assertTrue(status.has_official_base)
            self.assertTrue(status.has_official_security)
            self.assertFalse(status.cdrom_sources)
            with open(sources_path, encoding="utf-8") as file_obj:
                self.assertIn("# Disabled by basaltwater: URIs: cdrom:[Debian]/", file_obj.read())
            self.assertFalse(os.path.exists(os.path.join(apt_dir, "sources.list.d", MANAGED_SOURCE_FILENAME)))
        finally:
            shutil.rmtree(root)

    def test_disables_stale_official_suites_before_adding_current_sources(self):
        root, apt_dir = self._layout(
            os_release="ID=debian\nVERSION_CODENAME=trixie\n",
            sources_list=(
                "deb https://deb.debian.org/debian bookworm main non-free-firmware\n"
                "deb https://security.debian.org/debian-security bookworm-security "
                "main non-free-firmware\n"
            ),
        )
        try:
            import lib.apt_sources as apt_sources

            keyring = os.path.join(root, "usr", "share", "keyrings", "debian-archive-keyring.gpg")
            with open(keyring, "wb") as file_obj:
                file_obj.write(b"test keyring")
            original_keyring = apt_sources.DEBIAN_ARCHIVE_KEYRING
            apt_sources.DEBIAN_ARCHIVE_KEYRING = keyring
            try:
                status = ensure_debian_package_sources(apt_dir, os.path.join(root, "etc", "os-release"))
            finally:
                apt_sources.DEBIAN_ARCHIVE_KEYRING = original_keyring

            self.assertIsNotNone(status)
            assert status is not None
            self.assertTrue(status.has_official_base)
            self.assertTrue(status.has_official_security)
            self.assertEqual(
                {entry.suite for entry in status.entries},
                {"trixie", "trixie-updates", "trixie-security"},
            )
            with open(os.path.join(apt_dir, "sources.list"), encoding="utf-8") as file_obj:
                content = file_obj.read()
            self.assertIn("# Disabled by basaltwater: deb https://deb.debian.org/debian bookworm", content)
            self.assertTrue(os.path.isfile(os.path.join(apt_dir, "sources.list.basaltwater.bak")))
            managed_path = os.path.join(apt_dir, "sources.list.d", MANAGED_SOURCE_FILENAME)
            with open(managed_path, encoding="utf-8") as file_obj:
                managed_content = file_obj.read()
            self.assertIn("Components: main non-free-firmware", managed_content)
        finally:
            shutil.rmtree(root)

    def test_disables_cdrom_uri_on_deb822_continuation_line(self):
        root, apt_dir = self._layout(
            os_release="ID=debian\nVERSION_CODENAME=trixie\n",
            sources_list=(
                "deb https://deb.debian.org/debian trixie main\n"
                "deb https://security.debian.org/debian-security trixie-security main\n"
            ),
        )
        try:
            import lib.apt_sources as apt_sources

            keyring = os.path.join(root, "usr", "share", "keyrings", "debian-archive-keyring.gpg")
            with open(keyring, "wb") as file_obj:
                file_obj.write(b"test keyring")
            sources_path = os.path.join(apt_dir, "sources.list.d", "offline.sources")
            with open(sources_path, "w", encoding="utf-8") as file_obj:
                file_obj.write(
                    "Types: deb\n"
                    "URIs: https://deb.debian.org/debian\n"
                    " cdrom:[Debian]/\n"
                    "Suites: trixie\n"
                    "Components: main\n"
                )
            original_keyring = apt_sources.DEBIAN_ARCHIVE_KEYRING
            apt_sources.DEBIAN_ARCHIVE_KEYRING = keyring
            try:
                status = ensure_debian_package_sources(apt_dir, os.path.join(root, "etc", "os-release"))
            finally:
                apt_sources.DEBIAN_ARCHIVE_KEYRING = original_keyring

            self.assertIsNotNone(status)
            assert status is not None
            self.assertFalse(status.cdrom_sources)
            with open(sources_path, encoding="utf-8") as file_obj:
                content = file_obj.read()
            self.assertNotIn("cdrom:", content)
            self.assertIn("URIs: https://deb.debian.org/debian", content)
            self.assertIn(" cdrom:[Debian]/", Path(sources_path + ".basaltwater.bak").read_text())
        finally:
            shutil.rmtree(root)

    def test_stale_suite_cleanup_keeps_other_uri_and_suite_pairs(self):
        with tempfile.TemporaryDirectory() as directory:
            sources = Path(directory) / "sources.list.d"
            sources.mkdir()
            source = sources / "mixed.sources"
            original = (
                "Types: deb deb-src\nURIs: https://deb.debian.org/debian\n"
                " https://packages.example.test/repo\nSuites: bookworm\n trixie\n"
                "Components: main non-free-firmware\nSigned-By: /usr/share/keyrings/example.gpg\n"
            )
            source.write_text(original)
            source.chmod(0o600)
            original_stat = source.stat()
            self.assertEqual(_disable_stale_official_sources(directory, "trixie"), [str(source)])
            self.assertEqual(
                [(entry.uri, entry.suite) for entry in parse_apt_sources(directory)],
                [
                    ("https://deb.debian.org/debian", "trixie"),
                    ("https://packages.example.test/repo", "bookworm"),
                    ("https://packages.example.test/repo", "trixie"),
                ],
            )
            updated = source.read_text()
            for stanza in updated.strip().split("\n\n"):
                self.assertIn("Types: deb deb-src\n", stanza)
                self.assertIn("Components: main non-free-firmware\n", stanza)
                self.assertIn("Signed-By: /usr/share/keyrings/example.gpg", stanza)
            backup = source.with_suffix(".sources.basaltwater.bak")
            self.assertEqual(backup.read_text(), original)
            for path in (source, backup):
                info = path.stat()
                self.assertEqual(stat.S_IMODE(info.st_mode), 0o600)
                self.assertEqual((info.st_uid, info.st_gid), (original_stat.st_uid, original_stat.st_gid))
            self.assertEqual(_disable_stale_official_sources(directory, "trixie"), [])
            self.assertEqual(source.read_text(), updated)

    def test_stale_suite_cleanup_prunes_source_only_entries_without_counting_binary_coverage(self):
        with tempfile.TemporaryDirectory() as directory:
            sources = Path(directory) / "sources.list.d"
            sources.mkdir()
            classic = sources / "debian.list"
            deb822 = sources / "debian.sources"
            previous = "deb-src [signed-by=/archive.gpg] https://deb.debian.org/debian bookworm main\n"
            current = "deb-src https://deb.debian.org/debian trixie main\n"
            classic.write_text(previous + current)
            deb822.write_text(
                "Types: deb-src\nURIs: https://security.debian.org/debian-security\n"
                "Suites: bookworm-security trixie-security\nComponents: main\n"
            )
            self.assertEqual(_disable_stale_official_sources(directory, "trixie"), [str(classic), str(deb822)])
            self.assertEqual(classic.read_text(), "# Disabled by basaltwater: " + previous + current)
            self.assertIn("Types: deb-src\n", deb822.read_text())
            self.assertIn("Suites: trixie-security\n", deb822.read_text())
            self.assertNotIn("bookworm-security", deb822.read_text())
            self.assertEqual(_disable_stale_official_sources(directory, "trixie"), [])
            status = inspect_apt_sources("trixie", directory)
            self.assertFalse(status.has_official_base)
            self.assertFalse(status.has_official_security)

    def test_stale_suite_cleanup_recognizes_protected_debian_mirror_lists(self):
        with tempfile.TemporaryDirectory() as directory:
            apt = Path(directory)
            sources = apt / "sources.list.d"
            mirrors = apt / "mirrors"
            sources.mkdir()
            mirrors.mkdir(mode=0o755)
            for name, uri in (
                ("debian.list", "https://deb.debian.org/debian"),
                ("security.list", "https://deb.debian.org/debian-security"),
                ("custom.list", "https://packages.example.test/debian"),
            ):
                mirror = mirrors / name
                mirror.write_text(uri + "\n")
                mirror.chmod(0o644)
            classic = apt / "sources.list"
            old_source = f"deb-src mirror+file:{mirrors}/debian.list bookworm main\n"
            custom_source = f"deb mirror+file:{mirrors}/custom.list bookworm main\n"
            classic.write_text(old_source + custom_source)
            deb822 = sources / "security.sources"
            security_uri = f"mirror+file://{mirrors}/security.list"
            deb822.write_text(
                f"Types: deb deb-src\nURIs: {security_uri}\n"
                "Suites: bookworm-security trixie-security\nComponents: main\n"
            )

            self.assertEqual(_disable_stale_official_sources(directory, "trixie"), [str(classic), str(deb822)])
            self.assertEqual(classic.read_text(), "# Disabled by basaltwater: " + old_source + custom_source)
            self.assertEqual(
                {(entry.uri, entry.suite) for entry in parse_apt_sources(directory)},
                {(f"mirror+file:{mirrors}/custom.list", "bookworm"), (security_uri, "trixie-security")},
            )
            self.assertEqual(_disable_stale_official_sources(directory, "trixie"), [])

    def test_removes_redundant_managed_source_when_official_sources_exist(self):
        root, apt_dir = self._layout(
            os_release="ID=debian\nVERSION_CODENAME=trixie\n",
            sources_list=(
                "deb https://deb.debian.org/debian trixie main\n"
                "deb https://security.debian.org/debian-security trixie-security main\n"
            ),
        )
        try:
            import lib.apt_sources as apt_sources

            keyring = os.path.join(root, "usr", "share", "keyrings", "debian-archive-keyring.gpg")
            with open(keyring, "wb") as file_obj:
                file_obj.write(b"test keyring")
            managed_path = os.path.join(apt_dir, "sources.list.d", MANAGED_SOURCE_FILENAME)
            with open(managed_path, "w", encoding="utf-8") as file_obj:
                file_obj.write(
                    "# Managed by basaltwater. Do not edit\n"
                    "Types: deb\nURIs: https://deb.debian.org/debian\n"
                    "Suites: trixie\nComponents: main\n"
                )

            original_keyring = apt_sources.DEBIAN_ARCHIVE_KEYRING
            apt_sources.DEBIAN_ARCHIVE_KEYRING = keyring
            try:
                status = ensure_debian_package_sources(
                    apt_dir,
                    os.path.join(root, "etc", "os-release"),
                )
            finally:
                apt_sources.DEBIAN_ARCHIVE_KEYRING = original_keyring

            self.assertIsNotNone(status)
            self.assertFalse(os.path.exists(managed_path))
            self.assertTrue(os.path.isfile(f"{managed_path}.basaltwater.bak"))
        finally:
            shutil.rmtree(root)

    def test_managed_source_only_contains_missing_official_suite(self):
        root, apt_dir = self._layout(
            os_release="ID=debian\nVERSION_CODENAME=trixie\n",
            sources_list="deb https://deb.debian.org/debian trixie main\n",
        )
        try:
            import lib.apt_sources as apt_sources

            keyring = os.path.join(root, "usr", "share", "keyrings", "debian-archive-keyring.gpg")
            with open(keyring, "wb") as file_obj:
                file_obj.write(b"test keyring")
            original_keyring = apt_sources.DEBIAN_ARCHIVE_KEYRING
            apt_sources.DEBIAN_ARCHIVE_KEYRING = keyring
            try:
                status = ensure_debian_package_sources(
                    apt_dir,
                    os.path.join(root, "etc", "os-release"),
                )
            finally:
                apt_sources.DEBIAN_ARCHIVE_KEYRING = original_keyring

            self.assertIsNotNone(status)
            managed_path = os.path.join(apt_dir, "sources.list.d", MANAGED_SOURCE_FILENAME)
            with open(managed_path, encoding="utf-8") as file_obj:
                managed_content = file_obj.read()
            self.assertNotIn("Suites: trixie trixie-updates", managed_content)
            self.assertIn("Suites: trixie-security", managed_content)
        finally:
            shutil.rmtree(root)

    def test_reuses_debian_image_mirror_lists_and_removes_duplicate_managed_source(self):
        with tempfile.TemporaryDirectory() as directory:
            apt = Path(directory)
            sources = apt / "sources.list.d"
            mirrors = apt / "mirrors"
            sources.mkdir()
            mirrors.mkdir(mode=0o755)
            base = mirrors / "debian.list"
            security = mirrors / "debian-security.list"
            base.write_text("https://deb.debian.org/debian\n")
            security.write_text("# Debian security\nhttps://deb.debian.org/debian-security\n")
            base.chmod(0o644)
            security.chmod(0o644)
            source = sources / "debian.sources"
            configuration = (
                f"Types: deb deb-src\nURIs: mirror+file://{mirrors}/debian.list\n"
                "Suites: trixie trixie-updates trixie-backports\nComponents: main\n\n"
                f"Types: deb deb-src\nURIs: mirror+file:{mirrors}/debian-security.list\n"
                "Suites: trixie-security\nComponents: main\n"
            )
            source.write_text(configuration)
            managed = sources / MANAGED_SOURCE_FILENAME
            duplicate = (
                "# Managed by basaltwater\nTypes: deb\nURIs: https://deb.debian.org/debian\n"
                "Suites: trixie trixie-updates\nComponents: main\n"
            )
            managed.write_text(duplicate)
            release = apt / "os-release"
            release.write_text("ID=debian\nVERSION_CODENAME=trixie\n")
            with patch("lib.apt_sources._find_debian_archive_keyring", return_value=str(apt / "keyring")):
                for _ in range(2):
                    status = ensure_debian_package_sources(str(apt), str(release))
                    self.assertTrue(status.has_official_base and status.has_official_security)
                    self.assertFalse(managed.exists())
                    self.assertTrue(all(entry.uri.startswith("mirror+file:") for entry in status.entries))
                with_firmware = duplicate.replace("Components: main", "Components: main non-free-firmware")
                managed.write_text(with_firmware)
                ensure_debian_package_sources(str(apt), str(release))
                self.assertEqual(managed.read_text(), with_firmware)
            self.assertEqual(source.read_text(), configuration)
            self.assertEqual(Path(f"{managed}.basaltwater.bak").read_text(), duplicate)

    def test_missing_restricted_or_nonofficial_mirror_list_does_not_count_as_coverage(self):
        with tempfile.TemporaryDirectory() as directory:
            apt = Path(directory)
            mirrors = apt / "mirrors"
            mirrors.mkdir(mode=0o755)
            mirror = mirrors / "debian.list"
            (apt / "sources.list").write_text(f"deb mirror+file:{mirror} trixie main\n")
            for content in (None, "https://packages.example.test/debian\n", "https://[invalid\n",
                            "https://deb.debian.org/debian\tarch:arm64\n"):
                with self.subTest(content=content):
                    if content is not None:
                        mirror.write_text(content)
                        mirror.chmod(0o644)
                    self.assertFalse(inspect_apt_sources("trixie", str(apt)).has_official_base)
            mirror.write_text("https://deb.debian.org/debian\n")
            self.assertTrue(inspect_apt_sources("trixie", str(apt)).has_official_base)
            mirror.chmod(0o666)
            self.assertFalse(inspect_apt_sources("trixie", str(apt)).has_official_base)

    def test_rejects_non_debian_source_repair(self):
        root, apt_dir = self._layout(os_release="ID=ubuntu\nVERSION_CODENAME=noble\n")
        try:
            self.assertIsNone(
                ensure_debian_package_sources(apt_dir, os.path.join(root, "etc", "os-release"))
            )
            self.assertEqual(inspect_apt_sources("noble", apt_dir).entries, ())
        finally:
            shutil.rmtree(root)

    def test_repair_retains_managed_suites_after_other_sources_are_removed(self):
        for source in (
            "deb https://deb.debian.org/debian trixie main\n",
            "deb https://security.debian.org/debian-security trixie-security main\n",
        ):
            with self.subTest(source=source), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                apt_dir = root / "apt"
                (apt_dir / "sources.list.d").mkdir(parents=True)
                external = apt_dir / "sources.list"
                external.write_text(source, encoding="utf-8")
                release = root / "os-release"
                release.write_text("ID=debian\nVERSION_CODENAME=trixie\n", encoding="utf-8")
                keyring = root / "keyring.gpg"
                keyring.write_bytes(b"test keyring")

                with patch("lib.apt_sources._find_debian_archive_keyring", return_value=str(keyring)):
                    ensure_debian_package_sources(str(apt_dir), str(release))
                    external.unlink()
                    status = ensure_debian_package_sources(str(apt_dir), str(release))
                    self.assertTrue(status.has_official_base)
                    self.assertTrue(status.has_official_security)
                    managed = apt_dir / "sources.list.d" / MANAGED_SOURCE_FILENAME
                    before_rerun = managed.read_bytes()
                    ensure_debian_package_sources(str(apt_dir), str(release))
                    self.assertEqual(managed.read_bytes(), before_rerun)


if __name__ == "__main__":
    unittest.main()

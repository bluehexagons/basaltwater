"""Tests for zero-edit CachyOS pacman mirror verification and temporary fallback."""

from __future__ import annotations

import io
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request

from lib import cachyos_pacman_fallback as fallback
from lib.package_update_errors import PackageUpdateFailure
from lib.remote_utils import CommandTimeoutError
from scripts import cachyos_update as standalone_script


def _write_fixture_pacman_tree(root: Path) -> tuple[Path, Path, Path, Path]:
    v3_list = root / "cachyos-v3-mirrorlist"
    v3_list.write_text(
        "# generated list\n"
        "Server = https://mirror6.example.test/cachyos/repo/$arch_v3/$repo\n"
        "Server = https://mirror5.example.test/cachyos/repo/$arch_v3/$repo\n"
        "Server = https://cdn.example.test/repo/$arch_v3/$repo\n",
        encoding="utf-8",
    )
    base_list = root / "cachyos-mirrorlist"
    base_list.write_text(
        "Server = https://mirror6.example.test/cachyos/repo/$arch/$repo\n"
        "Server = https://cdn.example.test/repo/$arch/$repo\n",
        encoding="utf-8",
    )
    arch_list = root / "mirrorlist"
    arch_list.write_text(
        "Server = https://arch1.example.test/archlinux/$repo/os/$arch\n"
        "Server = https://arch2.example.test/archlinux/$repo/os/$arch\n",
        encoding="utf-8",
    )
    conf = root / "pacman.conf"
    conf.write_text(
        "[options]\n"
        "Architecture = auto\n"
        "DownloadUser = alpm\n"
        "IgnorePkg = custom-pkg\n"
        "SigLevel = Required DatabaseOptional\n"
        "\n"
        "[cachyos-v3] \n"
        f"Include = {v3_list} \n"
        "\n"
        "[cachyos-extra-v3] \n"
        f"Include = {v3_list} \n"
        "\n"
        "[cachyos]\n"
        f"Include = {base_list}\n"
        "\n"
        "[core]\n"
        f"Include = {arch_list}\n",
        encoding="utf-8",
    )
    return conf, v3_list, base_list, arch_list


class PacmanConfigLoadingTests(unittest.TestCase):
    def test_loads_options_trailing_spaces_includes_and_inline_servers(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            conf, v3_list, base_list, arch_list = _write_fixture_pacman_tree(root)
            with conf.open("a", encoding="utf-8") as handle:
                handle.write(
                    "\n[custom]\n"
                    "SigLevel = DatabaseNever\n"
                    "Server = https://inline1.example.test/$repo/$arch\n"
                    "Server = https://inline2.example.test/$repo/$arch\n"
                )
            parsed = fallback.load_pacman_config(
                str(conf), architecture="x86_64", require_root_owned=False,
            )

        self.assertEqual(parsed.architecture, "x86_64")
        self.assertEqual(parsed.gpg_dir, fallback.DEFAULT_GPG_DIR)
        self.assertEqual(
            [repo.name for repo in parsed.repos],
            ["cachyos-v3", "cachyos-extra-v3", "cachyos", "core", "custom"],
        )
        self.assertEqual(parsed.repos[0].includes, (str(v3_list),))
        self.assertEqual(len(parsed.include_servers[str(v3_list)]), 3)
        self.assertEqual(len(parsed.include_servers[str(base_list)]), 2)
        self.assertEqual(len(parsed.include_servers[str(arch_list)]), 2)
        self.assertEqual(parsed.repos[-1].sig_level, "DatabaseNever")
        self.assertEqual(len(parsed.repos[-1].servers), 2)

    def test_rejects_symlinks_and_unsafe_ownership_or_permissions(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            real = root / "real.conf"
            real.write_text("[options]\n", encoding="utf-8")
            link = root / "pacman.conf"
            link.symlink_to(real)
            with self.assertRaisesRegex(ValueError, "symlinked"):
                fallback.load_pacman_config(str(link), require_root_owned=False)

            real.chmod(0o666)
            with self.assertRaisesRegex(ValueError, "root-owned"):
                fallback.load_pacman_config(str(real), require_root_owned=True)


class MirrorProbingTests(unittest.TestCase):
    def test_unsigned_arch_repo_succeeds_on_404_sig_without_downloading(self):
        heads = {
            "https://arch1.example.test/archlinux/core/os/x86_64/core.db": (200, {}),
            "https://arch1.example.test/archlinux/core/os/x86_64/core.db.sig": (404, {}),
        }
        downloaded = []
        result = fallback.probe_mirror_for_repo(
            "core",
            "https://arch1.example.test/archlinux/$repo/os/$arch",
            arch="x86_64",
            head_fn=lambda url: heads[url],
            download_fn=lambda *args: downloaded.append(args),
        )
        self.assertTrue(result.ok)
        self.assertEqual(result.reason, "unsigned_db_ok")
        self.assertFalse(result.signed)
        self.assertEqual(downloaded, [])

    def test_db_sig_disabled_skips_sig_head(self):
        seen = []

        def fake_head(url):
            seen.append(url)
            return 200, {}

        result = fallback.probe_mirror_for_repo(
            "custom",
            "https://inline1.example.test/$repo/$arch",
            arch="x86_64",
            sig_level="DatabaseNever",
            head_fn=fake_head,
        )
        self.assertTrue(result.ok)
        self.assertEqual(result.reason, "db_sig_disabled_ok")
        self.assertEqual(seen, ["https://inline1.example.test/custom/x86_64/custom.db"])

    def test_fast_rejects_large_last_modified_skew_without_downloading(self):
        heads = {
            "https://mirror6.example.test/cachyos/repo/x86_64_v3/cachyos-extra-v3/cachyos-extra-v3.db": (
                200,
                {"last-modified": "Sat, 26 Dec 2026 05:38:00 GMT", "age": "65000"},
            ),
            "https://mirror6.example.test/cachyos/repo/x86_64_v3/cachyos-extra-v3/cachyos-extra-v3.db.sig": (
                200,
                {"last-modified": "Sat, 26 Dec 2026 07:39:00 GMT", "age": "120"},
            ),
        }
        downloaded = []
        result = fallback.probe_mirror_for_repo(
            "cachyos-extra-v3",
            "https://mirror6.example.test/cachyos/repo/$arch_v3/$repo",
            arch="x86_64",
            head_fn=lambda url: heads[url],
            download_fn=lambda *args: downloaded.append(args),
        )
        self.assertFalse(result.ok)
        self.assertEqual(result.reason, "last_modified_skew")
        self.assertEqual(downloaded, [])

    def test_healthy_cdn_with_different_age_headers_verifies_gpg_and_passes(self):
        heads = {
            "https://cdn.example.test/repo/x86_64_v3/cachyos-extra-v3/cachyos-extra-v3.db": (
                200,
                {"last-modified": "Sat, 26 Dec 2026 07:30:00 GMT", "age": "900"},
            ),
            "https://cdn.example.test/repo/x86_64_v3/cachyos-extra-v3/cachyos-extra-v3.db.sig": (
                200,
                {"last-modified": "Sat, 26 Dec 2026 07:39:00 GMT", "age": "5"},
            ),
        }

        def fake_download(_url, dest, _cap, _deadline):
            dest.write_bytes(b"fixture")

        result = fallback.probe_mirror_for_repo(
            "cachyos-extra-v3",
            "https://cdn.example.test/repo/$arch_v3/$repo",
            arch="x86_64",
            verify_gpg=True,
            head_fn=lambda url: heads[url],
            download_fn=fake_download,
            gpg_verify_fn=lambda _db, _sig, _dir: True,
        )
        self.assertTrue(result.ok)
        self.assertTrue(result.verified_gpg)
        self.assertEqual(result.reason, "gpg_verified")

    def test_bad_gpg_signature_is_rejected(self):
        heads = {
            "https://mirror6.example.test/cachyos/repo/x86_64_v3/cachyos-extra-v3/cachyos-extra-v3.db": (
                200,
                {"last-modified": "Sat, 26 Dec 2026 07:30:00 GMT"},
            ),
            "https://mirror6.example.test/cachyos/repo/x86_64_v3/cachyos-extra-v3/cachyos-extra-v3.db.sig": (
                200,
                {"last-modified": "Sat, 26 Dec 2026 07:35:00 GMT"},
            ),
        }
        result = fallback.probe_mirror_for_repo(
            "cachyos-extra-v3",
            "https://mirror6.example.test/cachyos/repo/$arch_v3/$repo",
            arch="x86_64",
            head_fn=lambda url: heads[url],
            download_fn=lambda _u, dest, _c, _d: dest.write_bytes(b"bad"),
            gpg_verify_fn=lambda _db, _sig, _dir: False,
        )
        self.assertFalse(result.ok)
        self.assertEqual(result.reason, "bad_signature")

    def test_age_skew_rejects_when_verify_gpg_false_and_no_last_modified(self):
        heads = {
            "https://mirror6.example.test/cachyos/repo/x86_64_v3/cachyos-extra-v3/cachyos-extra-v3.db": (
                200,
                {"age": "1000"},
            ),
            "https://mirror6.example.test/cachyos/repo/x86_64_v3/cachyos-extra-v3/cachyos-extra-v3.db.sig": (
                200,
                {"age": "10"},
            ),
        }
        result = fallback.probe_mirror_for_repo(
            "cachyos-extra-v3",
            "https://mirror6.example.test/cachyos/repo/$arch_v3/$repo",
            arch="x86_64",
            verify_gpg=False,
            head_fn=lambda url: heads[url],
        )
        self.assertFalse(result.ok)
        self.assertEqual(result.reason, "cache_age_skew")

    def test_parse_curl_headers_uses_final_redirect_block(self):
        raw = (
            "HTTP/1.1 302 Found\r\n"
            "Location: https://cdn.example.test/repo.db\r\n"
            "\r\n"
            "HTTP/2 200 \r\n"
            "Last-Modified: Sat, 26 Dec 2026 07:39:00 GMT\r\n"
            "Age: 15\r\n"
            "\r\n"
        )
        status, headers = fallback._parse_curl_headers(raw)
        self.assertEqual(status, 200)
        self.assertEqual(headers["last-modified"], "Sat, 26 Dec 2026 07:39:00 GMT")
        self.assertEqual(headers["age"], "15")
        self.assertNotIn("location", headers)

    def test_redirect_handler_blocks_non_http_schemes_and_redirect_loops(self):
        handler = fallback._SafeHttpRedirectHandler(max_redirects=2)
        req = urllib.request.Request("https://mirror.example.test/repo.db")
        with self.assertRaises(urllib.error.HTTPError):
            handler.redirect_request(req, None, 302, "Found", {}, "file:///etc/passwd")
        req._basaltwater_redirects = 2  # type: ignore[attr-defined]
        with self.assertRaises(urllib.error.HTTPError):
            handler.redirect_request(req, None, 302, "Found", {}, "https://mirror2.example.test/repo.db")


class MirrorSelectionAndTempConfigTests(unittest.TestCase):
    def test_re_verifies_earlier_repo_when_later_repo_invalidates_shared_mirror(self):
        with tempfile.TemporaryDirectory() as tmp:
            conf, _, _, _ = _write_fixture_pacman_tree(Path(tmp))
            parsed = fallback.load_pacman_config(str(conf), architecture="x86_64", require_root_owned=False)

        probed = []

        def fake_probe(repo, template, **_kwargs):
            host = fallback._extract_server_host(template)
            assert host is not None
            probed.append((repo, host))
            # Mirror6 passes on cachyos-v3 (listed first!) but fails on cachyos-extra-v3,
            # mirroring real CachyOS cache skew. Mirror5 fails on cachyos-extra-v3 too.
            if host == "mirror6.example.test" and repo == "cachyos-extra-v3":
                return fallback.MirrorProbeResult(repo, template, host, False, "bad_signature", signed=True)
            if host == "mirror5.example.test":
                return fallback.MirrorProbeResult(repo, template, host, False, "last_modified_skew", signed=True)
            return fallback.MirrorProbeResult(repo, template, host, True, "gpg_verified", signed=True, verified_gpg=True)

        selection = fallback.select_healthy_mirrors(parsed, probe_fn=fake_probe)
        self.assertTrue(selection.needs_fallback)
        self.assertEqual(selection.skipped_hosts, ("mirror6.example.test", "mirror5.example.test"))
        self.assertEqual(selection.unresolved_repos, ())
        # Earlier repo cachyos-v3 MUST have been re-verified against cdn.example.test!
        self.assertEqual(selection.selected_hosts["cachyos-v3"], "cdn.example.test")
        self.assertEqual(selection.selected_hosts["cachyos-extra-v3"], "cdn.example.test")
        self.assertEqual(selection.selected_hosts["cachyos"], "cdn.example.test")
        self.assertEqual(selection.selected_hosts["core"], "arch1.example.test")
        self.assertTrue(set(selection.selected_hosts.values()).isdisjoint(selection.skipped_hosts))
        self.assertEqual(selection.fallback_hosts, ("cdn.example.test",))
        self.assertIn(("cachyos-v3", "cdn.example.test"), probed)

    def test_affected_repos_expands_to_sibling_cachyos_repos_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            conf, _, _, _ = _write_fixture_pacman_tree(Path(tmp))
            parsed = fallback.load_pacman_config(str(conf), architecture="x86_64", require_root_owned=False)

        probed_repos = []

        def fake_probe(repo, template, **_kwargs):
            host = fallback._extract_server_host(template)
            assert host is not None
            probed_repos.append((repo, host))
            ok = host == "cdn.example.test"
            return fallback.MirrorProbeResult(repo, template, host, ok, "gpg_verified" if ok else "bad_signature")

        selection = fallback.select_healthy_mirrors(
            parsed, affected_repos=("cachyos-extra-v3",), probe_fn=fake_probe,
        )
        self.assertNotIn("core", selection.selected_hosts)
        self.assertEqual(
            set(selection.selected_hosts),
            {"cachyos-extra-v3", "cachyos-v3", "cachyos"},
        )
        self.assertEqual(selection.skipped_hosts, ("mirror6.example.test", "mirror5.example.test"))

    def test_max_candidates_one_checks_only_primary_mirror_for_every_repo(self):
        with tempfile.TemporaryDirectory() as tmp:
            conf, _, _, _ = _write_fixture_pacman_tree(Path(tmp))
            parsed = fallback.load_pacman_config(str(conf), architecture="x86_64", require_root_owned=False)

        probed = []

        def fake_probe(repo, template, **_kwargs):
            host = fallback._extract_server_host(template)
            assert host is not None
            probed.append((repo, host))
            ok = host != "mirror6.example.test"
            return fallback.MirrorProbeResult(repo, template, host, ok, "unsigned_db_ok" if ok else "bad_signature")

        selection = fallback.select_healthy_mirrors(parsed, max_candidates=1, probe_fn=fake_probe)
        self.assertEqual(selection.skipped_hosts, ("mirror6.example.test",))
        self.assertEqual(selection.unresolved_repos, ("cachyos-v3", "cachyos-extra-v3", "cachyos"))
        self.assertEqual(selection.selected_hosts, {"core": "arch1.example.test"})
        self.assertEqual(probed, [("cachyos-v3", "mirror6.example.test"), ("core", "arch1.example.test")])

    def test_temporary_config_preserves_options_filters_mirrors_and_cleans_up(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            conf, v3_list, base_list, arch_list = _write_fixture_pacman_tree(root)
            with conf.open("a", encoding="utf-8") as handle:
                handle.write(
                    "\n[inline-repo]\n"
                    "Server = https://mirror6.example.test/inline/$repo\n"
                    "Server = https://cdn.example.test/inline/$repo\n"
                )
            original_conf = conf.read_text(encoding="utf-8")
            original_v3 = v3_list.read_text(encoding="utf-8")
            parsed = fallback.load_pacman_config(str(conf), architecture="x86_64", require_root_owned=False)
            selection = fallback.FallbackSelection(
                skipped_hosts=("mirror6.example.test", "mirror5.example.test"),
                selected_hosts={
                    "cachyos-v3": "cdn.example.test",
                    "cachyos-extra-v3": "cdn.example.test",
                    "cachyos": "cdn.example.test",
                },
                verified_repos=("cachyos-v3", "cachyos-extra-v3", "cachyos"),
                probes=(),
                needs_fallback=True,
            )

            with fallback.temporary_fallback_pacman_config(parsed, selection) as temp_cfg:
                temp_path = Path(temp_cfg.config_path)
                self.assertTrue(temp_path.is_file())
                self.assertEqual(stat.S_IMODE(temp_path.parent.stat().st_mode), 0o700)
                self.assertEqual(stat.S_IMODE(temp_path.stat().st_mode), 0o600)
                rendered = temp_path.read_text(encoding="utf-8")
                self.assertIn("SigLevel = Required DatabaseOptional", rendered)
                self.assertIn("IgnorePkg = custom-pkg", rendered)
                self.assertIn("DownloadUser = alpm", rendered)
                # Untouched Arch mirrorlist stays directly referenced.
                self.assertIn(f"Include = {arch_list}", rendered)
                # Broken inline server is commented out while healthy one stays.
                self.assertIn("# Skipped broken mirror by basaltwater fallback: Server = https://mirror6.example.test/inline/$repo", rendered)
                self.assertIn("Server = https://cdn.example.test/inline/$repo", rendered)
                # Rewritten include files contain only non-skipped mirrors.
                temp_lists = [p for p in temp_path.parent.iterdir() if p.name != "pacman.conf"]
                self.assertEqual(len(temp_lists), 2)
                for mirrorlist in temp_lists:
                    text = mirrorlist.read_text(encoding="utf-8")
                    self.assertNotIn("mirror6.example.test", text)
                    self.assertNotIn("mirror5.example.test", text)
                    self.assertIn("https://cdn.example.test/", text)

            self.assertFalse(temp_path.exists())
            self.assertEqual(conf.read_text(encoding="utf-8"), original_conf)
            self.assertEqual(v3_list.read_text(encoding="utf-8"), original_v3)
            self.assertTrue(base_list.is_file())


class RetryAndStandaloneTests(unittest.TestCase):
    def test_retry_skips_non_mirror_failures_and_runs_temporary_syyu_on_mirror_failure(self):
        conflict = PackageUpdateFailure(
            manager="pacman",
            category="package_conflict",
            upstream=True,
            recoverable=True,
            summary="conflict",
            guidance="resolve",
        )
        self.assertFalse(fallback.can_retry_with_mirror_fallback(conflict))
        self.assertEqual(fallback.retry_pacman_upgrade_with_fallback(conflict), (None, None))

        sig_failure = PackageUpdateFailure(
            manager="pacman",
            category="mirror_signature",
            upstream=True,
            recoverable=True,
            summary="bad sig",
            guidance="fix",
            affected=("cachyos-extra-v3",),
        )
        with tempfile.TemporaryDirectory() as tmp:
            conf, _, _, _ = _write_fixture_pacman_tree(Path(tmp))
            parsed = fallback.load_pacman_config(str(conf), architecture="x86_64", require_root_owned=False)
            selection = fallback.FallbackSelection(
                skipped_hosts=("mirror6.example.test",),
                selected_hosts={"cachyos-extra-v3": "cdn.example.test"},
                verified_repos=("cachyos-extra-v3",),
                probes=(),
                needs_fallback=True,
            )
            seen_commands = []

            def fake_run(cmd, **kwargs):
                seen_commands.append((cmd, kwargs))
                self.assertTrue(Path(cmd[cmd.index("--config") + 1]).is_file())
                return subprocess.CompletedProcess(cmd, 0, "", "")

            with patch.object(fallback, "load_pacman_config", return_value=parsed), \
                    patch.object(fallback, "select_healthy_mirrors", return_value=selection), \
                    patch.object(fallback.os, "geteuid", return_value=1000), \
                    patch.object(fallback, "run", side_effect=fake_run), \
                    patch("sys.stdout", new_callable=io.StringIO):
                result, returned_sel = fallback.retry_pacman_upgrade_with_fallback(sig_failure, noconfirm=True)

        self.assertIsNotNone(result)
        assert result is not None
        self.assertEqual(result.returncode, 0)
        self.assertEqual(returned_sel, selection)
        cmd, kwargs = seen_commands[0]
        self.assertEqual(cmd[:3], ["sudo", "pacman", "--config"])
        self.assertEqual(cmd[4:], ["-Syyu", "--noconfirm"])
        self.assertTrue(kwargs["interactive"])
        self.assertTrue(kwargs["tee_output"])
        self.assertEqual(kwargs["env"]["LC_ALL"], "C.UTF-8")

    def test_standalone_check_only_and_dry_run_never_run_pacman_or_sudo(self):
        with tempfile.TemporaryDirectory() as tmp:
            conf, _, _, _ = _write_fixture_pacman_tree(Path(tmp))
            parsed = fallback.load_pacman_config(str(conf), architecture="x86_64", require_root_owned=False)
            selection = fallback.FallbackSelection(
                skipped_hosts=("mirror6.example.test",),
                selected_hosts={"cachyos-extra-v3": "cdn.example.test"},
                verified_repos=("cachyos-extra-v3",),
                probes=(
                    fallback.MirrorProbeResult("cachyos-extra-v3", "https://mirror6.example.test/$repo", "mirror6.example.test", False, "bad_signature"),
                    fallback.MirrorProbeResult("cachyos-extra-v3", "https://cdn.example.test/$repo", "cdn.example.test", True, "gpg_verified"),
                ),
                needs_fallback=True,
            )
            with patch("lib.cachyos.is_cachyos", return_value=True), \
                    patch.object(fallback.shutil, "which", return_value="/usr/bin/pacman"), \
                    patch.object(fallback, "load_pacman_config", return_value=parsed), \
                    patch.object(fallback, "select_healthy_mirrors", return_value=selection) as select_mock, \
                    patch.object(fallback, "run") as run_mock, \
                    patch("sys.stdout", new_callable=io.StringIO) as out:
                self.assertEqual(fallback.run_standalone_cachyos_update(check_only=True), 0)
                self.assertEqual(fallback.run_standalone_cachyos_update(dry_run=True), 0)

        run_mock.assert_not_called()
        self.assertEqual(select_mock.call_count, 2)
        text = out.getvalue()
        self.assertIn("bad_signature", text)
        self.assertIn("gpg_verified", text)
        self.assertIn("[DRY-RUN] Would run: sudo pacman --config <temporary-pacman.conf> -Syyu", text)

    def test_standalone_success_reports_follow_up_and_classifies_untranslated_output(self):
        for noconfirm in (False, True):
            with self.subTest(noconfirm=noconfirm), tempfile.TemporaryDirectory() as tmp:
                conf, _, _, _ = _write_fixture_pacman_tree(Path(tmp))
                parsed = fallback.load_pacman_config(str(conf), architecture="x86_64", require_root_owned=False)
                with patch("lib.cachyos.is_cachyos", return_value=True), \
                        patch("lib.cachyos._no_new_privs", return_value=False), \
                        patch.object(fallback.os, "geteuid", return_value=1000), \
                        patch.object(fallback.shutil, "which", return_value="/usr/bin/pacman"), \
                        patch.object(fallback, "load_pacman_config", return_value=parsed), \
                        patch.object(fallback, "run", return_value=subprocess.CompletedProcess([], 0, "", "")) as run_mock, \
                        patch("common.cachyos_cleanup.print_pending_package_configs") as configs, \
                        patch("common.cachyos_reboot.print_reboot_notice") as restart, \
                        patch("sys.stdout", new_callable=io.StringIO):
                    self.assertEqual(
                        fallback.run_standalone_cachyos_update(no_fallback=True, noconfirm=noconfirm), 0)
                configs.assert_called_once_with()
                restart.assert_called_once_with()
                env = run_mock.call_args.kwargs["env"]
                if noconfirm:
                    self.assertEqual(env["LC_ALL"], "C.UTF-8")
                else:
                    self.assertIsNone(env)  # Prompts keep the user's language.

    def test_standalone_failure_skips_follow_up_advice(self):
        with tempfile.TemporaryDirectory() as tmp:
            conf, _, _, _ = _write_fixture_pacman_tree(Path(tmp))
            parsed = fallback.load_pacman_config(str(conf), architecture="x86_64", require_root_owned=False)
            with patch("lib.cachyos.is_cachyos", return_value=True), \
                    patch("lib.cachyos._no_new_privs", return_value=False), \
                    patch.object(fallback.os, "geteuid", return_value=1000), \
                    patch.object(fallback.shutil, "which", return_value="/usr/bin/pacman"), \
                    patch.object(fallback, "load_pacman_config", return_value=parsed), \
                    patch.object(fallback, "run", return_value=subprocess.CompletedProcess([], 1, "", "")), \
                    patch("common.cachyos_cleanup.print_pending_package_configs") as configs, \
                    patch("common.cachyos_reboot.print_reboot_notice") as restart, \
                    patch("sys.stdout", new_callable=io.StringIO):
                self.assertEqual(fallback.run_standalone_cachyos_update(no_fallback=True), 1)
        configs.assert_not_called()
        restart.assert_not_called()

    def test_standalone_rejects_non_cachyos_and_no_new_privs(self):
        with patch("lib.cachyos.is_cachyos", return_value=False), \
                patch("sys.stdout", new_callable=io.StringIO) as out:
            self.assertEqual(fallback.run_standalone_cachyos_update(check_only=True), 1)
        self.assertIn("requires a CachyOS host", out.getvalue())

        with tempfile.TemporaryDirectory() as tmp:
            conf, _, _, _ = _write_fixture_pacman_tree(Path(tmp))
            parsed = fallback.load_pacman_config(str(conf), architecture="x86_64", require_root_owned=False)
            with patch("lib.cachyos.is_cachyos", return_value=True), \
                    patch("lib.cachyos._no_new_privs", return_value=True), \
                    patch.object(fallback.os, "geteuid", return_value=1000), \
                    patch.object(fallback.shutil, "which", return_value="/usr/bin/pacman"), \
                    patch.object(fallback, "load_pacman_config", return_value=parsed), \
                    patch.object(fallback, "run") as run_mock, \
                    patch("sys.stdout", new_callable=io.StringIO) as out:
                self.assertEqual(fallback.run_standalone_cachyos_update(no_fallback=True), 1)
        run_mock.assert_not_called()
        self.assertIn("NoNewPrivs=1", out.getvalue())

    def test_standalone_script_forwards_cli_flags_and_handles_timeout(self):
        with patch.object(standalone_script, "run_standalone_cachyos_update", return_value=0) as runner:
            self.assertEqual(
                standalone_script.main(["--check-only", "--dry-run", "--noconfirm", "--no-fallback"]),
                0,
            )
        runner.assert_called_once_with(
            dry_run=True,
            check_only=True,
            noconfirm=True,
            no_fallback=True,
        )

        with tempfile.TemporaryDirectory() as tmp:
            conf, _, _, _ = _write_fixture_pacman_tree(Path(tmp))
            parsed = fallback.load_pacman_config(str(conf), architecture="x86_64", require_root_owned=False)
            with patch("lib.cachyos.is_cachyos", return_value=True), \
                    patch("lib.cachyos._no_new_privs", return_value=False), \
                    patch.object(fallback.os, "geteuid", return_value=1000), \
                    patch.object(fallback.shutil, "which", return_value="/usr/bin/pacman"), \
                    patch.object(fallback, "load_pacman_config", return_value=parsed), \
                    patch.object(fallback, "run", side_effect=CommandTimeoutError("pacman", 60)), \
                    patch("sys.stdout", new_callable=io.StringIO) as out:
                self.assertEqual(fallback.run_standalone_cachyos_update(no_fallback=True), 124)
        self.assertIn("timed out", out.getvalue())


if __name__ == "__main__":
    unittest.main()

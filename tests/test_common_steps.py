"""Tests for common setup steps."""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, call, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from common.common_steps import (
    AV_TOOL_PACKAGES,
    CLI_TOOL_PACKAGES,
    CONTROL_PLANE_PACKAGES,
    DATA_ANALYSIS_PACKAGES,
    GL_TOOL_PACKAGES,
    _ensure_vm_setup_user_sudoers,
    _run_as_login_user,
    check_debian_package_sources,
    configure_locale,
    configure_time_sync,
    ensure_python_alias,
    generate_ssh_key,
    install_av_tools,
    install_cli_tools,
    install_control_plane_tools,
    install_data_analysis_tools,
    install_gl_tools,
    update_and_upgrade_packages,
)
from lib.config import SetupConfig


class TestUpdateAndUpgradePackages(unittest.TestCase):
    @patch("common.common_steps.check_debian_package_sources")
    @patch("common.common_steps.run")
    def test_refresh_failure_does_not_upgrade_or_record_completion(self, run, _sources):
        run.return_value = MagicMock(returncode=100, stderr="mirror unavailable")
        with tempfile.TemporaryDirectory() as directory:
            marker = os.path.join(directory, "complete")
            with patch("common.common_steps.PACKAGE_UPDATE_MARKER", marker):
                with self.assertRaisesRegex(RuntimeError, "mirror unavailable"):
                    update_and_upgrade_packages(SetupConfig(host="host", username="root", system_type="server_lite"))
            self.assertFalse(os.path.exists(marker))
        run.assert_called_once()

    @patch("common.common_steps.check_debian_package_sources")
    @patch("common.common_steps.run")
    def test_updates_and_upgrades_packages(self, mock_run, mock_check_sources):
        order = []

        def run_side_effect(command, *_args, **_kwargs):
            order.append(command)
            return MagicMock(returncode=0)

        mock_run.side_effect = run_side_effect

        with tempfile.TemporaryDirectory() as temporary:
            with patch(
                "common.common_steps.PACKAGE_UPDATE_MARKER",
                os.path.join(temporary, "state", "package-update-complete"),
            ):
                update_and_upgrade_packages(
                    SetupConfig(
                        host="testhost",
                        username="testuser",
                        system_type="server_lite",
                    )
                )

        mock_check_sources.assert_called_once()
        self.assertEqual(
            order[0],
            "apt-get -o DPkg::Lock::Timeout=300 -o APT::Update::Error-Mode=any "
            "-o Dpkg::Use-Pty=0 update -q",
        )
        expected_dpkg_options = (
            "-o Dpkg::Options::=--force-confdef "
            "-o Dpkg::Options::=--force-confold"
        )
        self.assertEqual(
            order[1],
            "apt-get -o DPkg::Lock::Timeout=300 "
            f"upgrade -y -q --with-new-pkgs --no-remove {expected_dpkg_options}",
        )
        self.assertEqual(
            order[2],
            "apt-get -o DPkg::Lock::Timeout=300 "
            f"autoremove -y -qq {expected_dpkg_options}",
        )

    @patch("common.common_steps.check_debian_package_sources")
    @patch("common.common_steps.run")
    def test_skips_completed_package_reconciliation(self, mock_run, mock_check_sources):
        with tempfile.TemporaryDirectory() as temporary:
            marker = os.path.join(temporary, "package-update-complete")
            open(marker, "w", encoding="utf-8").close()
            with patch("common.common_steps.PACKAGE_UPDATE_MARKER", marker):
                update_and_upgrade_packages(
                    SetupConfig(
                        host="testhost",
                        username="testuser",
                        system_type="server_lite",
                    )
                )

        mock_run.assert_not_called()
        mock_check_sources.assert_called_once()

    @patch("common.common_steps.check_debian_package_sources")
    @patch("common.common_steps.run")
    def test_refresh_defers_upstream_apt_failures_when_already_reconciled(self, mock_run, _sources):
        from lib.package_update_errors import deferred_updates

        with tempfile.TemporaryDirectory() as temporary:
            marker = os.path.join(temporary, "package-update-complete")
            open(marker, "w", encoding="utf-8").close()
            with patch("common.common_steps.PACKAGE_UPDATE_MARKER", marker):
                # Upstream mirror hash mismatch during apt-get update skips upgrade/autoremove.
                mock_run.return_value = MagicMock(
                    returncode=100,
                    stdout="",
                    stderr="E: Failed to fetch https://deb.debian.org/debian/dists/trixie/InRelease  Hash Sum mismatch\n",
                )
                config = SetupConfig(host="testhost", username="testuser", system_type="server_lite", refresh_packages=True)
                update_and_upgrade_packages(config)
                self.assertEqual(mock_run.call_count, 1)
                self.assertEqual(deferred_updates(config)[0].failure.category, "mirror_hash_mismatch")

                # Local dpkg corruption still fails closed even on refresh.
                mock_run.reset_mock()
                mock_run.return_value = MagicMock(
                    returncode=100,
                    stdout="",
                    stderr="E: dpkg was interrupted, you must manually run 'dpkg --configure -a'\n",
                )
                config_local = SetupConfig(host="testhost", username="testuser", system_type="server_lite", refresh_packages=True)
                with self.assertRaisesRegex(RuntimeError, "dpkg"):
                    update_and_upgrade_packages(config_local)


class TestTimeSynchronization(unittest.TestCase):
    @patch("common.common_steps.install_package")
    @patch(
        "common.common_steps.is_package_installed",
        side_effect=lambda package: package == "chrony",
    )
    @patch("common.common_steps.run")
    @patch("common.common_steps.can_manage_time_sync", return_value=False)
    def test_unprivileged_container_disables_guest_time_daemons(
        self,
        mock_can_manage,
        mock_run,
        _is_installed,
        mock_install,
    ):
        configure_time_sync(
            SetupConfig(
                host="testhost",
                username="testuser",
                system_type="server_lite",
                machine_type="unprivileged",
                timezone="America/Chicago",
            )
        )

        mock_can_manage.assert_called_once_with("unprivileged")
        mock_run.assert_any_call("systemctl disable --now chrony", check=False)
        mock_run.assert_any_call(
            "timedatectl set-timezone America/Chicago",
            check=False,
        )
        self.assertFalse(
            any(
                "systemd-timesyncd" in call.args[0]
                for call in mock_run.call_args_list
            )
        )
        mock_install.assert_not_called()

    @patch("common.common_steps.os.path.realpath", return_value="/usr/share/zoneinfo/America/Chicago")
    @patch("common.common_steps.os.path.islink", return_value=True)
    @patch("common.common_steps.install_package")
    @patch("common.common_steps.is_package_installed", return_value=False)
    @patch("common.common_steps.run")
    @patch("common.common_steps.can_manage_time_sync", return_value=True)
    def test_skips_chrony_enable_start_and_timezone_when_already_configured(
        self, _can_manage, mock_run, _is_installed, _install, _islink, _realpath,
    ):
        def run_command(command, **_kwargs):
            if command == "systemctl is-enabled chrony":
                return MagicMock(returncode=0, stdout="enabled\n")
            if command == "systemctl is-active chrony":
                return MagicMock(returncode=0, stdout="active\n")
            return MagicMock(returncode=0, stdout="")

        mock_run.side_effect = run_command
        configure_time_sync(
            SetupConfig(
                host="testhost",
                username="testuser",
                system_type="server_lite",
                machine_type="vm",
                timezone="America/Chicago",
            )
        )
        commands = [call.args[0] for call in mock_run.call_args_list]
        self.assertEqual(commands, ["systemctl is-enabled chrony", "systemctl is-active chrony"])


class TestControlPlanePackages(unittest.TestCase):
    def test_uses_debian_trixie_dns_package_name(self):
        self.assertIn("bind9-dnsutils", CONTROL_PLANE_PACKAGES)
        self.assertNotIn("dnsutils", CONTROL_PLANE_PACKAGES)


class TestDevelopmentToolPackages(unittest.TestCase):
    def setUp(self):
        self.vim_dir = Path(self.enterContext(tempfile.TemporaryDirectory())) / "vim"
        self.enterContext(patch("common.common_steps._VIM_CONFIG_DIR", self.vim_dir))

    @patch("common.common_steps.os.path.isfile", return_value=True)
    @patch("common.common_steps.os.path.lexists", return_value=False)
    @patch("common.common_steps.shutil.which", side_effect=["/usr/bin/python3", None])
    @patch("common.common_steps.run")
    def test_python_alias_is_added_when_missing(
        self, mock_run, _which, _lexists, _isfile
    ):
        ensure_python_alias(
            SetupConfig(host="testhost", username="agent", system_type="agent_vm")
        )

        mock_run.assert_called_once_with(
            "ln -s /usr/bin/python3 /usr/local/bin/python"
        )

    def test_python_alias_accepts_existing_matching_symlink_when_not_on_path(self):
        with tempfile.TemporaryDirectory() as directory:
            executable_path = os.path.join(directory, "python3.11")
            python3_path = os.path.join(directory, "python3")
            alias_path = os.path.join(directory, "python")
            with open(executable_path, "w", encoding="utf-8"):
                pass
            os.symlink(executable_path, python3_path)
            os.symlink(executable_path, alias_path)

            with (
                patch("common.common_steps._PYTHON_ALIAS_PATH", alias_path),
                patch(
                    "common.common_steps.shutil.which",
                    side_effect=[python3_path, None],
                ),
                patch("common.common_steps.run") as mock_run,
            ):
                result = ensure_python_alias(
                    SetupConfig(
                        host="testhost", username="agent", system_type="agent_vm"
                    )
                )

            self.assertEqual(result, python3_path)
            self.assertTrue(os.path.islink(alias_path))
            self.assertEqual(os.readlink(alias_path), executable_path)
            mock_run.assert_not_called()

    def test_python_alias_rejects_existing_unmanaged_entries(self):
        for entry_kind in ("conflicting_symlink", "dangling_symlink", "regular_file"):
            with self.subTest(entry_kind=entry_kind), tempfile.TemporaryDirectory() as directory:
                python3_path = os.path.join(directory, "python3")
                alias_path = os.path.join(directory, "python")
                other_path = os.path.join(directory, "other-python")
                with open(python3_path, "w", encoding="utf-8"):
                    pass
                if entry_kind == "conflicting_symlink":
                    with open(other_path, "w", encoding="utf-8"):
                        pass
                    os.symlink(other_path, alias_path)
                elif entry_kind == "dangling_symlink":
                    os.symlink(os.path.join(directory, "missing"), alias_path)
                else:
                    with open(alias_path, "w", encoding="utf-8") as stream:
                        stream.write("unmanaged python command\n")

                with (
                    patch("common.common_steps._PYTHON_ALIAS_PATH", alias_path),
                    patch(
                        "common.common_steps.shutil.which",
                        side_effect=[python3_path, None],
                    ),
                    patch("common.common_steps.run") as mock_run,
                ):
                    with self.assertRaisesRegex(RuntimeError, "unmanaged path"):
                        ensure_python_alias(
                            SetupConfig(
                                host="testhost", username="agent", system_type="agent_vm"
                            )
                        )

                self.assertTrue(os.path.lexists(alias_path))
                mock_run.assert_not_called()

    @patch("common.common_steps.shutil.which", side_effect=["/usr/bin/python3", "/usr/bin/python"])
    @patch("common.common_steps.run")
    def test_python_alias_keeps_existing_command(self, mock_run, _which):
        ensure_python_alias(
            SetupConfig(host="testhost", username="agent", system_type="agent_vm")
        )
        mock_run.assert_not_called()

    def test_cli_baseline_contains_small_agent_tools(self):
        self.assertTrue(
            {
                "ripgrep",
                "jq",
                "sqlite3",
                "file",
                "tree",
                "make",
                "patch",
            }.issubset(
                CLI_TOOL_PACKAGES
            )
        )

    def test_large_analysis_packages_are_not_in_cli_baseline(self):
        self.assertTrue(
            {
                "python3-matplotlib",
                "python3-numpy",
                "python3-pandas",
                "python3-scipy",
            }.issubset(DATA_ANALYSIS_PACKAGES)
        )
        self.assertTrue(set(CLI_TOOL_PACKAGES).isdisjoint(DATA_ANALYSIS_PACKAGES))
        self.assertNotIn("jupyterlab", DATA_ANALYSIS_PACKAGES)

    def test_stream_progress_and_desktop_openers_are_outside_headless_baseline(self):
        for packages in (CLI_TOOL_PACKAGES, CONTROL_PLANE_PACKAGES):
            self.assertTrue({"pv", "xdg-utils"}.isdisjoint(packages))

    def test_av_packages_are_not_in_cli_baseline(self):
        self.assertEqual(
            set(AV_TOOL_PACKAGES),
            {"ffmpeg", "imagemagick", "libimage-exiftool-perl"},
        )
        self.assertTrue(set(CLI_TOOL_PACKAGES).isdisjoint(AV_TOOL_PACKAGES))

    def test_gl_packages_are_not_in_cli_baseline(self):
        self.assertEqual(set(GL_TOOL_PACKAGES), {"apitrace", "mesa-utils"})
        self.assertTrue(set(CLI_TOOL_PACKAGES).isdisjoint(GL_TOOL_PACKAGES))

    @patch("common.common_steps.run")
    @patch("common.common_steps.missing_packages")
    def test_editor_bundles_install_vim_and_activate_the_shipped_defaults(
        self, mock_missing, mock_run
    ):
        mock_run.return_value = MagicMock(returncode=0)
        config = SetupConfig(host="testhost", username="agent", system_type="agent_vm")
        for installer, packages in (
            (install_cli_tools, (*CLI_TOOL_PACKAGES, "shellcheck")),
            (install_control_plane_tools, CONTROL_PLANE_PACKAGES),
        ):
            directory = self.vim_dir / installer.__name__
            with self.subTest(installer=installer.__name__), patch("common.common_steps._VIM_CONFIG_DIR", directory):
                mock_missing.side_effect = [list(packages), []]
                installer(config)
                command = shlex.split(mock_run.call_args.args[0])
                self.assertIn("DPkg::Lock::Timeout=300", command)
                self.assertTrue(set(packages).issubset(command))
                self.assertIn("vim", command)
                self.assertNotIn("neovim", command)
                site = directory / "vimrc.local"
                defaults = directory / "basaltwater.vim"
                self.assertEqual(site.read_text(), f"source {defaults}\n")
                self.assertEqual(site.stat().st_mode & 0o777, 0o644)
                self.assertEqual(defaults.stat().st_mode & 0o777, 0o644)

    @patch("common.common_steps.run")
    @patch("common.common_steps.missing_packages")
    def test_data_analysis_installer_requests_only_opt_in_bundle(
        self, mock_missing, mock_run
    ):
        mock_missing.side_effect = [list(DATA_ANALYSIS_PACKAGES), []]
        mock_run.return_value = MagicMock(returncode=0)

        install_data_analysis_tools(
            SetupConfig(
                host="testhost",
                username="agent",
                system_type="agent_vm",
                install_data_analysis_tools=True,
            )
        )

        command = mock_run.call_args.args[0]
        for package in DATA_ANALYSIS_PACKAGES:
            with self.subTest(package=package):
                self.assertIn(f" {package}", command)
        for package in CLI_TOOL_PACKAGES:
            with self.subTest(default_package=package):
                self.assertNotIn(f" {package}", command)

    @patch("common.common_steps.run")
    @patch("common.common_steps.missing_packages")
    def test_av_installer_requests_only_opt_in_bundle(
        self, mock_missing, mock_run
    ):
        mock_missing.side_effect = [list(AV_TOOL_PACKAGES), []]
        mock_run.return_value = MagicMock(returncode=0)

        install_av_tools(
            SetupConfig(
                host="testhost",
                username="agent",
                system_type="agent_vm",
                install_av_tools=True,
            )
        )

        command = mock_run.call_args.args[0]
        for package in AV_TOOL_PACKAGES:
            with self.subTest(package=package):
                self.assertIn(f" {package}", command)
        for package in CLI_TOOL_PACKAGES:
            with self.subTest(default_package=package):
                self.assertNotIn(f" {package}", command)

    @patch("common.common_steps.run")
    @patch("common.common_steps.missing_packages")
    def test_gl_installer_requests_only_opt_in_bundle(
        self, mock_missing, mock_run
    ):
        mock_missing.side_effect = [list(GL_TOOL_PACKAGES), []]
        mock_run.return_value = MagicMock(returncode=0)

        install_gl_tools(
            SetupConfig(
                host="testhost",
                username="agent",
                system_type="agent_vm",
                install_gl_tools=True,
            )
        )

        command = mock_run.call_args.args[0]
        for package in GL_TOOL_PACKAGES:
            with self.subTest(package=package):
                self.assertIn(f" {package}", command)
        for package in CLI_TOOL_PACKAGES:
            with self.subTest(default_package=package):
                self.assertNotIn(f" {package}", command)

    def test_bundle_installs_only_missing_packages_and_observes_them_again(self):
        config = SetupConfig(host="testhost", username="agent", system_type="agent_vm")
        for installer, packages in (
            (install_cli_tools, (*CLI_TOOL_PACKAGES, "shellcheck")),
            (install_control_plane_tools, CONTROL_PLANE_PACKAGES),
            (install_data_analysis_tools, DATA_ANALYSIS_PACKAGES),
            (install_av_tools, AV_TOOL_PACKAGES),
            (install_gl_tools, GL_TOOL_PACKAGES),
        ):
            with self.subTest(installer=installer.__name__), \
                    patch("common.common_steps.missing_packages", side_effect=[[packages[0]], []]) as probe, \
                    patch("common.common_steps.run", return_value=MagicMock(returncode=0)) as run:
                installer(config)
                self.assertEqual(probe.call_args_list, [call(packages), call([packages[0]])])
                self.assertEqual(shlex.split(run.call_args.args[0])[-1:], [packages[0]])
                run.assert_called_once()

    def test_bundle_failure_is_fatal_for_both_apt_errors_and_incomplete_installation(self):
        config = SetupConfig(host="testhost", username="agent", system_type="agent_vm")
        for code, missing, remaining in (
            (100, list(CLI_TOOL_PACKAGES), list(CLI_TOOL_PACKAGES)),
            (100, ["jq"], []),
            (0, ["jq"], ["jq"]),
        ):
            with self.subTest(code=code), \
                    patch("common.common_steps.missing_packages", side_effect=[missing, remaining]), \
                    patch("common.common_steps.run", return_value=MagicMock(returncode=code)), \
                    self.assertRaisesRegex(RuntimeError, "CLI tool installation failed:") as raised:
                install_cli_tools(config)
            self.assertTrue(str(raised.exception).endswith(", ".join(remaining or missing)))
            self.assertFalse(self.vim_dir.exists())

    def test_installed_bundles_and_previews_do_not_run_apt(self):
        config = SetupConfig(host="testhost", username="agent", system_type="agent_vm")
        for preview in (True, False):
            with self.subTest(preview=preview), \
                    patch("common.common_steps.is_dry_run", return_value=preview), \
                    patch("common.common_steps.missing_packages", return_value=[]) as probe, \
                    patch("common.common_steps.run") as run:
                install_cli_tools(config)
                run.assert_not_called()
                self.assertEqual(probe.call_count, int(not preview))
                self.assertEqual((self.vim_dir / "vimrc.local").is_file(), not preview)

    @patch("common.common_steps.missing_packages", return_value=[])
    def test_vim_rerun_refreshes_only_the_managed_file(self, _missing):
        config = SetupConfig(host="testhost", username="agent", system_type="agent_vm")
        self.vim_dir.mkdir()
        site = self.vim_dir / "vimrc.local"
        site.write_text("set nonumber\n")
        defaults = self.vim_dir / "basaltwater.vim"
        defaults.write_text("old defaults\n")
        install_cli_tools(config)
        self.assertIn("set number", defaults.read_text())
        installed = defaults.stat()
        install_control_plane_tools(config)
        self.assertEqual(defaults.stat().st_ino, installed.st_ino)
        self.assertEqual(site.read_text(), "set nonumber\n")
        self.assertFalse(site.is_symlink())

    @unittest.skipUnless(shutil.which("vim") and shutil.which("rg"), "requires Vim and ripgrep")
    @patch("common.common_steps.missing_packages", return_value=[])
    def test_site_vimrc_supports_overrides_and_ripgrep_quickfix_locations(self, _missing):
        install_cli_tools(SetupConfig(host="testhost", username="agent", system_type="agent_vm"))
        site = self.vim_dir / "vimrc.local"
        with site.open("a", encoding="utf-8") as stream:
            stream.write("set nonumber scrolloff=2\n")
        home = self.vim_dir.parent
        rg_config = home / "ripgreprc"
        rg_config.write_text("--json\n")
        project = home / "project"
        project.mkdir()
        (project / "two words.py").write_text("pass\n# SearchNeedle\n")
        (project / "ignored.py").write_text("# SearchNeedle\n")
        (project / ".ignore").write_text("ignored.py\n")
        check = home / "check.vim"
        check.write_text("""\
silent grep! searchneedle .
cc
call assert_equal(1, len(getqflist()))
call assert_equal('two words.py', expand('%:t'))
call assert_equal([2, 3], getpos('.')[1:2])
call assert_equal('python', &filetype)
call assert_equal([0, 2], [&number, &scrolloff])
call assert_equal([1, 1], [&ignorecase, &smartcase])
call assert_equal([1, 1], [&linebreak, &breakindent])
call assert_equal(0, &list)
call writefile(v:errors, $HOME . '/errors')
qall!
""")
        # Load the installed site vimrc before Vim's own no-user-vimrc fallback.
        result = subprocess.run(
            ["vim", "-Nu", "DEFAULTS", "--cmd", "execute 'source' fnameescape($SITE_VIMRC)",
             "-n", "-i", "NONE", "--noplugin", "-es", "-V1", "-S", str(check)],
            cwd=project, env={"HOME": str(home), "PATH": os.environ["PATH"],
                              "SITE_VIMRC": str(site), "RIPGREP_CONFIG_PATH": str(rg_config)},
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((home / "errors").read_text(), "")


class TestUserCommandEnvironment(unittest.TestCase):
    @patch("common.common_steps.run")
    def test_invalid_account_or_home_is_rejected_before_running_commands(self, mock_run):
        for username, home in (
            ("invalid user", "/home/agent"), ("agent", "home/agent"),
            ("agent", "/home/agent\nother"), ("agent", ""),
        ):
            with self.subTest(username=username, home=home), self.assertRaises(ValueError):
                _run_as_login_user(username, home, "true")
        mock_run.assert_not_called()

    @patch("common.common_steps.run")
    def test_login_user_commands_use_target_home_and_system_path(self, mock_run):
        _run_as_login_user("agent", "/home/agent", "command -v codex")

        command = mock_run.call_args.args[0]
        self.assertIn("HOME=/home/agent", command)
        self.assertIn("-u GH_TOKEN -u GITHUB_TOKEN -u GH_CONFIG_DIR", command)
        self.assertIn('XDG_RUNTIME_DIR="/run/user/$(id -u)"', command)
        self.assertIn(
            'DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/$(id -u)/bus"', command
        )
        self.assertIn("PATH=/home/agent/.local/bin:/home/agent/.opencode/bin", command)
        self.assertIn("/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", command)
        self.assertNotIn("/home/developer", command)

    @patch("common.common_steps.run")
    def test_root_login_keeps_its_own_github_environment(self, mock_run):
        _run_as_login_user("root", "/root", "true")

        command = mock_run.call_args.args[0]
        self.assertIn("HOME=/root", command)
        self.assertNotIn("-u GH_TOKEN", command)
        self.assertNotIn("-u GITHUB_TOKEN", command)
        self.assertNotIn("-u GH_CONFIG_DIR", command)

    def test_machine_output_excludes_login_banner_and_preserves_exit_code(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            startup = home / "startup.sh"
            startup.write_text("printf 'Welcome'; trap 'echo Goodbye' EXIT\n", encoding="utf-8")
            launcher = home / "bash"
            launcher.write_text(
                '#!/bin/sh\nBASH_ENV="$TEST_LOGIN_STARTUP" exec /bin/bash "$@"\n',
                encoding="utf-8",
            )
            launcher.chmod(0o755)

            def run_shell(command, **kwargs):
                shell = shlex.split(command)[-5:]
                return subprocess.run(
                    ["/bin/bash", *shell[1:]],
                    env={"HOME": directory, "PATH": f"{directory}:/usr/bin:/bin",
                         "TEST_LOGIN_STARTUP": str(startup)},
                    text=True, **kwargs,
                )

            with patch("common.common_steps.run", side_effect=run_shell):
                result = _run_as_login_user(
                    "agent", directory, "echo v26.15.0 && (exit 7)",
                    check=False, capture_output=True, command_stdout_only=True,
                )

        self.assertEqual(result.returncode, 7, result.stderr)
        self.assertEqual(result.stdout, "v26.15.0\n")
        self.assertEqual(result.stderr, "WelcomeGoodbye\n")


class TestUserSSHKeys(unittest.TestCase):
    @patch("common.common_steps.run")
    @patch("common.common_steps._run_as_login_user")
    def test_fresh_ssh_directory_and_keys_are_created_as_the_target_user(self, run_as_user, root_run):
        with tempfile.TemporaryDirectory(prefix="ssh home ") as home, patch(
            "common.common_steps.get_user_home", return_value=home
        ):
            config = SetupConfig(host="host", username="agent", system_type="server_dev")
            generate_ssh_key(config)
            username, actual_home, script = run_as_user.call_args.args
            self.assertEqual((username, actual_home), ("agent", home))
            commands = script.split(" && ")
            self.assertEqual(shlex.split(commands[1]), ["mkdir", "-p", f"{home}/.ssh"])
            self.assertEqual(shlex.split(commands[2]), ["chmod", "700", f"{home}/.ssh"])
            self.assertIn(f"{home}/.ssh/id_ed25519", shlex.split(commands[3]))
            self.assertEqual(shlex.split(commands[3])[0], "ssh-keygen")
        root_run.assert_not_called()

    @patch("common.common_steps._run_as_login_user")
    def test_existing_key_is_preserved_and_symlink_directory_is_rejected(self, run_as_user):
        with tempfile.TemporaryDirectory() as home, patch(
            "common.common_steps.get_user_home", return_value=home
        ):
            config = SetupConfig(host="host", username="root", system_type="server_dev")
            directory = os.path.join(home, ".ssh")
            os.mkdir(directory)
            key = os.path.join(directory, "id_ed25519")
            with open(key, "w", encoding="utf-8") as stream:
                stream.write("existing key")
            generate_ssh_key(config)
            with open(key, encoding="utf-8") as stream:
                self.assertEqual(stream.read(), "existing key")
            os.unlink(key)
            os.rmdir(directory)
            os.symlink(home, directory)
            with self.assertRaisesRegex(RuntimeError, "SSH path"):
                generate_ssh_key(config)
        run_as_user.assert_not_called()


class TestVMSudoers(unittest.TestCase):
    @patch("common.common_steps.os.chown")
    @patch("common.common_steps.run")
    def test_installs_validated_sudoers_drop_in_with_mode_0440(
        self, mock_run, mock_chown
    ):
        mock_run.return_value = MagicMock(returncode=0)
        config = SetupConfig(
            host="testhost",
            username="agent",
            system_type="workstation_dev",
            machine_type="vm",
            nopasswd=True,
        )

        with tempfile.TemporaryDirectory() as temporary:
            with patch("common.common_steps.VM_SETUP_SUDOERS_DIR", temporary):
                _ensure_vm_setup_user_sudoers(config)

            sudoers_path = os.path.join(temporary, "basaltwater-agent")
            self.assertEqual(
                os.stat(sudoers_path).st_mode & 0o777,
                0o440,
            )
            with open(sudoers_path, encoding="utf-8") as file_obj:
                self.assertEqual(
                    file_obj.read(), "agent ALL=(ALL) NOPASSWD:ALL\n"
                )

        mock_run.assert_called_once()
        self.assertIn("visudo -cf", mock_run.call_args.args[0])
        self.assertTrue(mock_chown.called)

    @patch("common.common_steps.run")
    def test_repairs_existing_wrong_mode(self, mock_run):
        mock_run.return_value = MagicMock(returncode=0)
        config = SetupConfig(
            host="testhost",
            username="agent",
            system_type="workstation_dev",
            machine_type="vm",
            nopasswd=True,
        )

        with tempfile.TemporaryDirectory() as temporary:
            sudoers_path = os.path.join(temporary, "basaltwater-agent")
            with open(sudoers_path, "w", encoding="utf-8") as file_obj:
                file_obj.write("agent ALL=(ALL) NOPASSWD:ALL\n")
            os.chmod(sudoers_path, 0o644)
            with patch("common.common_steps.VM_SETUP_SUDOERS_DIR", temporary), \
                patch("common.common_steps.os.chown"):
                _ensure_vm_setup_user_sudoers(config)
            self.assertEqual(os.stat(sudoers_path).st_mode & 0o777, 0o440)

    @patch("common.common_steps.run")
    def test_ignores_non_vm_setup(self, mock_run):
        with tempfile.TemporaryDirectory() as temporary, patch(
            "common.common_steps.VM_SETUP_SUDOERS_DIR", temporary
        ):
            _ensure_vm_setup_user_sudoers(
                SetupConfig(
                    host="testhost",
                    username="agent",
                    system_type="server_lite",
                    machine_type="hardware",
                )
            )
        mock_run.assert_not_called()

    def test_default_removes_managed_passwordless_rule(self):
        config = SetupConfig(
            host="testhost",
            username="agent",
            system_type="agent_vm",
            machine_type="vm",
        )

        with tempfile.TemporaryDirectory() as temporary:
            sudoers_path = os.path.join(temporary, "basaltwater-agent")
            with open(sudoers_path, "w", encoding="utf-8") as file_obj:
                file_obj.write("agent ALL=(ALL) NOPASSWD:ALL\n")
            with patch("common.common_steps.VM_SETUP_SUDOERS_DIR", temporary):
                _ensure_vm_setup_user_sudoers(config)
            self.assertFalse(os.path.exists(sudoers_path))

    def test_default_refuses_modified_sudoers_rule(self):
        config = SetupConfig(
            host="testhost",
            username="agent",
            system_type="agent_vm",
            machine_type="vm",
        )

        with tempfile.TemporaryDirectory() as temporary:
            sudoers_path = os.path.join(temporary, "basaltwater-agent")
            with open(sudoers_path, "w", encoding="utf-8") as file_obj:
                file_obj.write("agent ALL=(ALL) NOPASSWD:/usr/bin/apt\n")
            with patch("common.common_steps.VM_SETUP_SUDOERS_DIR", temporary):
                with self.assertRaisesRegex(
                    RuntimeError, "Refusing to remove modified sudoers policy"
                ):
                    _ensure_vm_setup_user_sudoers(config)


class TestConfigureLocale(unittest.TestCase):
    def test_skips_sed_and_locale_gen_when_locale_is_already_compiled(self):
        with tempfile.TemporaryDirectory() as directory:
            env_path = Path(directory) / "environment"
            env_path.write_text("PATH=/usr/bin\n", encoding="utf-8")
            locale_gen = Path(directory) / "locale.gen"
            locale_gen.write_text("# C.UTF-8 UTF-8\nen_US.UTF-8 UTF-8\n", encoding="utf-8")
            commands: list[str] = []

            def fake_run(command, **_kwargs):
                commands.append(command)
                if command == "locale -a":
                    return MagicMock(returncode=0, stdout="C\nC.utf8\nen_US.utf8\nPOSIX\n")
                return MagicMock(returncode=0, stdout="")

            real_open = open

            def patched_open(path, *args, **kwargs):
                if path == "/etc/environment":
                    return real_open(env_path, *args, **kwargs)
                if path == "/etc/locale.gen":
                    return real_open(locale_gen, *args, **kwargs)
                return real_open(path, *args, **kwargs)

            with (
                patch("common.common_steps.file_contains", return_value=False),
                patch("common.common_steps.is_dry_run", return_value=False),
                patch("common.common_steps.install_package"),
                patch("common.common_steps.run", side_effect=fake_run),
                patch("builtins.open", side_effect=patched_open),
            ):
                configure_locale(SetupConfig(host="testhost", username="agent", system_type="server_lite"))

            self.assertEqual(commands, ["locale -a", "update-locale LANG=en_US.UTF-8 LC_ALL=en_US.UTF-8"])
            self.assertIn("LANG=en_US.UTF-8\nLC_ALL=en_US.UTF-8\n", env_path.read_text(encoding="utf-8"))

    def test_runs_sed_and_locale_gen_when_locale_is_not_compiled(self):
        with tempfile.TemporaryDirectory() as directory:
            env_path = Path(directory) / "environment"
            env_path.write_text("", encoding="utf-8")
            locale_gen = Path(directory) / "locale.gen"
            locale_gen.write_text("# en_US.UTF-8 UTF-8\n", encoding="utf-8")
            commands: list[str] = []

            def fake_run(command, **_kwargs):
                commands.append(command)
                if command == "locale -a":
                    return MagicMock(returncode=0, stdout="C\nC.utf8\nPOSIX\n")
                return MagicMock(returncode=0, stdout="")

            real_open = open

            def patched_open(path, *args, **kwargs):
                if path == "/etc/environment":
                    return real_open(env_path, *args, **kwargs)
                if path == "/etc/locale.gen":
                    return real_open(locale_gen, *args, **kwargs)
                return real_open(path, *args, **kwargs)

            with (
                patch("common.common_steps.file_contains", return_value=False),
                patch("common.common_steps.is_dry_run", return_value=False),
                patch("common.common_steps.install_package"),
                patch("common.common_steps.run", side_effect=fake_run),
                patch("builtins.open", side_effect=patched_open),
            ):
                configure_locale(SetupConfig(host="testhost", username="agent", system_type="server_lite"))

            self.assertEqual(
                commands,
                [
                    "sed -i 's/# en_US.UTF-8 UTF-8/en_US.UTF-8 UTF-8/' /etc/locale.gen",
                    "locale -a",
                    "locale-gen",
                    "update-locale LANG=en_US.UTF-8 LC_ALL=en_US.UTF-8",
                ],
            )


class TestDebianPackageSources(unittest.TestCase):
    @patch("common.common_steps.ensure_debian_package_sources")
    def test_checks_sources_before_package_update(self, mock_ensure):
        check_debian_package_sources(
            SetupConfig(host="testhost", username="testuser", system_type="server_lite")
        )
        mock_ensure.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()

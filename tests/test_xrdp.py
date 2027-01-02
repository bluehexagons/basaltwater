"""Tests for XRDP configuration functions."""

from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch

from lib.config import SetupConfig
from desktop.xrdp_steps import (
    _XRDP_BACKPORTS_MINIMUM,
    _configure_xrdp_frontend_identity,
    _detect_xrdp_glamor_render_node,
    _ensure_user_in_group,
    _generate_sesman_ini,
    _generate_xrdp_ini,
    _generate_xorg_conf,
    _install_xrdp_packages,
    _remove_legacy_xrdp_socket_environment,
    _validate_xrdp_tls_certificate,
    _verify_xrdp_listener,
    _warn_unrestricted_xrdp,
    harden_xrdp,
    install_xrdp,
    stop_unneeded_xrdp,
)
from desktop.desktop_environment_steps import configure_xfce_for_rdp, install_desktop
from desktop.session_steps import install_session_runtime
from lib.xrdp_certificate import XrdpCertificateHealth


class TestGenerateSesmanIni(unittest.TestCase):
    """Test sesman.ini generation."""

    def setUp(self):
        self.config = SetupConfig(
            host="agent-vm",
            username="agent",
            system_type="workstation_dev",
        )
    
    def test_generates_valid_ini_format(self):
        """sesman.ini should have proper INI sections."""
        result = _generate_sesman_ini(self.config)
        
        # Check required sections exist
        self.assertIn("[Globals]", result)
        self.assertIn("[Security]", result)
        self.assertIn("[Sessions]", result)
        self.assertIn("[Logging]", result)
        self.assertIn("[Xorg]", result)
        
    def test_uses_xorg_backend_only(self):
        """Should use Xorg backend, not Xvnc."""
        result = _generate_sesman_ini(self.config)
        
        # Xorg section should exist
        self.assertIn("[Xorg]", result)
        self.assertIn("param=/usr/local/libexec/basaltwater-xrdp-Xorg", result)
        self.assertIn("param=xrdp/xorg.conf", result)
        self.assertNotIn("param=/etc/X11/xrdp/xorg.conf", result)
        self.assertIn("param=.local/share/xorg/Xorg.%s.log", result)
        self.assertNotIn("param=.xorgxrdp.%s.log", result)
        
        # Xvnc section should NOT exist
        self.assertNotIn("[Xvnc]", result)
        self.assertNotIn("Xvnc", result)
        
    def test_does_not_include_unsupported_end_session_command(self):
        result = _generate_sesman_ini(self.config)

        self.assertNotIn("EndSessionCommand", result)
        
    def test_security_settings(self):
        """Should include security restrictions."""
        result = _generate_sesman_ini(self.config)
        
        # Security settings
        self.assertIn("AllowRootLogin=false", result)
        self.assertIn("TerminalServerUsers=basaltwater-desktop", result)
        self.assertIn("AllowAlternateShell=false", result)
        self.assertIn("EnableUserWindowManager=false", result)
        self.assertIn("AlwaysGroupCheck=true", result)

    def test_renders_native_session_lifecycle_policy(self):
        self.config.rdp_idle_timeout = 14400

        result = _generate_sesman_ini(self.config)

        self.assertIn("MaxSessions=1", result)
        self.assertIn("KillDisconnected=false", result)
        self.assertIn("DisconnectedTimeLimit=0", result)
        self.assertIn("IdleTimeLimit=14400", result)
        self.assertIn("SessionSockdirGroup=xrdp", result)
        self.assertIn("param=/usr/local/libexec/basaltwater-xrdp-Xorg", result)


class TestGenerateXrdpIni(unittest.TestCase):
    def test_project_template_renders_without_policy_placeholders(self):
        template_path = (
            Path(__file__).resolve().parents[1]
            / "desktop"
            / "config"
            / "xrdp.ini.template"
        )
        config = SetupConfig(
            host="agent-vm",
            username="agent",
            system_type="workstation_dev",
        )

        rendered = _generate_xrdp_ini(config, template_path.read_text(encoding="utf-8"))

        self.assertNotIn("{RDP_", rendered)
        self.assertIn("[Channels]", rendered)
        self.assertIn("drdynvc=true", rendered)
        self.assertIn("rdpdr=false", rendered)
        self.assertIn("rail=false", rendered)
        self.assertIn("xrdpvr=false", rendered)
        self.assertIn("certificate=/etc/xrdp/cert.pem", rendered)
        self.assertIn("key_file=/etc/xrdp/key.pem", rendered)
        self.assertIn("runtime_user=xrdp\nruntime_group=xrdp\n", rendered)
        self.assertNotIn("channel_code", rendered)
        xorg_section = rendered.split("[Xorg]\n", 1)[1]
        self.assertNotIn("\nip=", xorg_section)

    def test_renders_listener_and_secure_coding_channel_defaults(self):
        template = (
            "port={RDP_LISTENER}\n"
            "rdpdr={RDP_DRIVE_REDIRECTION}\n"
            "rdpsnd={RDP_AUDIO}\n"
            "cliprdr={RDP_CLIPBOARD}\n"
        )
        config = SetupConfig(
            host="agent-vm",
            username="agent",
            system_type="workstation_dev",
        )

        rendered = _generate_xrdp_ini(config, template)

        self.assertIn("port=tcp://127.0.0.1:3389", rendered)
        self.assertIn("rdpdr=false", rendered)
        self.assertIn("rdpsnd=false", rendered)
        self.assertIn("cliprdr=true", rendered)

    def test_renders_explicit_channel_policy(self):
        template = (
            "port={RDP_LISTENER}\n"
            "rdpdr={RDP_DRIVE_REDIRECTION}\n"
            "rdpsnd={RDP_AUDIO}\n"
            "cliprdr={RDP_CLIPBOARD}\n"
        )
        config = SetupConfig(
            host="agent-vm",
            username="agent",
            system_type="workstation_dev",
            rdp_bind_address="10.0.0.25",
            enable_rdp=True,
            rdp_clipboard=False,
            rdp_drive_redirection=True,
            rdp_audio=True,
        )

        rendered = _generate_xrdp_ini(config, template)

        self.assertIn("port=tcp://10.0.0.25:3389", rendered)
        self.assertIn("rdpdr=true", rendered)
        self.assertIn("rdpsnd=true", rendered)
        self.assertIn("cliprdr=false", rendered)

    def test_renders_explicit_ipv6_listener(self):
        config = SetupConfig(host="vm", username="agent", system_type="workstation_dev",
                             enable_rdp=True, rdp_bind_address="2001:db8::10")
        self.assertEqual(_generate_xrdp_ini(config, "port={RDP_LISTENER}"), "port=tcp6://{2001:db8::10}:3389")


class TestXrdpListenerPolicy(unittest.TestCase):
    def test_listener_requires_the_configured_address_and_service_identity(self):
        config = SetupConfig(host="vm", username="agent", system_type="workstation_dev")
        with patch("desktop.xrdp_steps.pwd.getpwnam", return_value=SimpleNamespace(pw_uid=100)), \
             patch("desktop.xrdp_steps.grp.getgrnam", return_value=SimpleNamespace(gr_gid=101)), \
             patch("desktop.xrdp_steps.time.monotonic", side_effect=[0, 5, 0, 5, 0, 5, 0, 5, 0]), \
             patch("desktop.xrdp_steps.run") as run:
            unprivileged = "Uid:\t100\t100\t100\t100\nGid:\t101\t101\t101\t101\n"
            for bind, owner, identity, error in (
                ("0.0.0.0", 42, unprivileged, "a different or additional TCP listener"),
                ("127.0.0.1", 23, unprivileged, "no TCP listener could be attributed"),
                ("127.0.0.1", 42, "Uid:\t0\t0\t0\t0\nGid:\t0\t0\t0\t0\n",
                 "found UIDs 0 0 0 0 and GIDs 0 0 0 0"),
                ("127.0.0.1", 42, "Uid:\t100\t100\t0\t100\nGid:\t101\t101\t101\t101\n",
                 "found UIDs 100 100 0 100 and GIDs 101 101 101 101"),
                ("127.0.0.1", 42, unprivileged, None),
            ):
                with self.subTest(bind=bind, owner=owner, identity=identity):
                    run.side_effect = [
                        SimpleNamespace(stdout="ActiveState=active\nResult=success\nMainPID=42\n"),
                        SimpleNamespace(stdout=f'LISTEN 0 50 {bind}:3389 0.0.0.0:* users:(("xrdp",pid={owner},fd=9))\n'),
                        SimpleNamespace(stdout=""),
                        SimpleNamespace(stdout=identity),
                    ]
                    if error is None:
                        _verify_xrdp_listener(config)
                    else:
                        with self.assertRaisesRegex(RuntimeError, error):
                            _verify_xrdp_listener(config)

    def test_listener_failure_reports_the_service_exit_state(self):
        config = SetupConfig(host="vm", username="agent", system_type="workstation_dev")
        with (
            patch("desktop.xrdp_steps.pwd.getpwnam", return_value=SimpleNamespace(pw_uid=100)),
            patch("desktop.xrdp_steps.grp.getgrnam", return_value=SimpleNamespace(gr_gid=101)),
            patch("desktop.xrdp_steps.time.monotonic", side_effect=[0, 5]),
            patch("desktop.xrdp_steps.run", return_value=SimpleNamespace(
                stdout="MainPID=0\nResult=exit-code\nActiveState=failed\n",
            )),
        ):
            with self.assertRaisesRegex(RuntimeError, "no main process .*state=failed, result=exit-code"):
                _verify_xrdp_listener(config)

    def test_headless_setup_stops_only_a_managed_frontend(self):
        config = SetupConfig(host="vm", username="admin", system_type="server_lite")
        from plugins.server import build_server_steps

        self.assertIn(stop_unneeded_xrdp, [step for _name, step in build_server_steps(config)])
        with TemporaryDirectory() as directory, \
             patch("desktop.xrdp_steps.can_manage_system_services", return_value=True), \
             patch("desktop.xrdp_steps.is_package_installed", return_value=True), \
             patch("desktop.xrdp_steps.is_dry_run", return_value=False), \
             patch("desktop.xrdp_steps._XRDP_CONFIG", str(Path(directory) / "xrdp.ini")), \
             patch("desktop.xrdp_steps._XRDP_SESMAN_CONFIG", str(Path(directory) / "sesman.ini")), \
             patch("desktop.xrdp_steps.run") as run:
            (Path(directory) / "xrdp.ini").write_text("[Globals]\nport=3389\n")
            stop_unneeded_xrdp(config)
            run.assert_not_called()
            (Path(directory) / "sesman.ini").write_text("[Xorg]\nparam=/usr/local/libexec/basaltwater-xrdp-Xorg\n")
            stop_unneeded_xrdp(config)
            run.assert_called_once_with("systemctl disable --now xrdp")


class TestXrdpAdvisoryWarning(unittest.TestCase):
    def config(self, **settings):
        return SetupConfig(host="workstation.example", username="agent", system_type="workstation_dev", **settings)

    @patch("desktop.xrdp_steps.run", return_value=SimpleNamespace(returncode=0))
    @patch("builtins.print")
    def test_warns_for_older_versions_with_default_or_wildcard_access(self, output, command):
        for settings in ({}, {"rdp_allowed_sources": ["0.0.0.0/0"]}):
            with self.subTest(settings=settings):
                _warn_unrestricted_xrdp(self.config(enable_rdp=True, **settings), "0.10.7-1~bpo13+1")
                command.assert_called_once_with(
                    ["dpkg", "--compare-versions", "0.10.7-1~bpo13+1", "lt", "0.10.8"], check=False,
                )
                self.assertIn("Direct RDP has no source restriction", output.call_args.args[0])
                self.assertIn("--rdp-source", output.call_args.args[0])
                command.reset_mock()
                output.reset_mock()

    @patch("desktop.xrdp_steps.run", return_value=SimpleNamespace(returncode=1))
    @patch("builtins.print")
    def test_fixed_version_and_restricted_listeners_stay_quiet(self, output, command):
        for settings in (
            {"enable_rdp": False},
            {"enable_rdp": True, "rdp_bind_address": "127.0.0.1"},
            {"enable_rdp": True, "rdp_allowed_sources": ["198.51.100.9"]},
        ):
            with self.subTest(settings=settings):
                _warn_unrestricted_xrdp(self.config(**settings), "0.10.7-1")
                command.assert_not_called()

        _warn_unrestricted_xrdp(self.config(enable_rdp=True), "0.10.8-1~bpo13+1")
        command.assert_called_once()
        output.assert_not_called()


class TestEnsureUserInGroup(unittest.TestCase):
    """Test xRDP group membership helper."""

    @patch('desktop.xrdp_steps.run')
    def test_returns_false_when_adduser_fails(self, mock_run):
        """Should not report a change if adduser fails."""
        mock_run.side_effect = [
            Mock(returncode=1, stdout="", stderr=""),
            Mock(returncode=1, stdout="", stderr="permission denied"),
        ]

        result = _ensure_user_in_group("xrdp", "ssl-cert")

        self.assertFalse(result)

    @patch('desktop.xrdp_steps.run')
    def test_returns_true_only_after_verified_membership_change(self, mock_run):
        """Should verify membership after a successful add."""
        mock_run.side_effect = [
            Mock(returncode=1, stdout="", stderr=""),
            Mock(returncode=0, stdout="", stderr=""),
            Mock(returncode=0, stdout="", stderr=""),
        ]

        result = _ensure_user_in_group("xrdp", "ssl-cert")

        self.assertTrue(result)

    @patch('desktop.xrdp_steps.run')
    def test_returns_false_when_membership_cannot_be_verified(self, mock_run):
        """Should not report a change if membership cannot be verified after adduser."""
        mock_run.side_effect = [
            Mock(returncode=1, stdout="", stderr=""),
            Mock(returncode=0, stdout="", stderr=""),
            Mock(returncode=1, stdout="", stderr=""),
        ]

        result = _ensure_user_in_group("xrdp", "ssl-cert")

        self.assertFalse(result)


class TestDetectXrdpGlamorRenderNode(unittest.TestCase):
    """Test the opt-in xorgxrdp glamor detection path."""

    @patch("desktop.xrdp_steps.run")
    @patch("desktop.xrdp_steps._ensure_user_in_group")
    @patch("desktop.xrdp_steps._find_xrdp_glamor_render_node")
    def test_returns_accessible_supported_node(
        self, mock_find, mock_ensure_group, mock_run
    ):
        mock_find.return_value = ("/dev/dri/renderD128", "i915")
        mock_run.return_value = Mock(returncode=0, stdout="", stderr="")

        result = _detect_xrdp_glamor_render_node("testuser")

        self.assertEqual(result, ("/dev/dri/renderD128", "i915"))
        mock_ensure_group.assert_called_once_with("testuser", "render")
        mock_run.assert_called_once_with(
            "runuser -u testuser -- test -r /dev/dri/renderD128"
            " -a -w /dev/dri/renderD128",
            check=False,
        )

    @patch("desktop.xrdp_steps.run")
    @patch("desktop.xrdp_steps._ensure_user_in_group")
    @patch("desktop.xrdp_steps._find_xrdp_glamor_render_node")
    def test_falls_back_when_node_is_not_accessible(
        self, mock_find, mock_ensure_group, mock_run
    ):
        mock_find.return_value = ("/dev/dri/renderD128", "amdgpu")
        mock_run.return_value = Mock(returncode=1, stdout="", stderr="")

        result = _detect_xrdp_glamor_render_node("testuser")

        self.assertIsNone(result)
        mock_ensure_group.assert_called_once_with("testuser", "render")

    @patch("desktop.xrdp_steps._ensure_user_in_group")
    @patch("desktop.xrdp_steps._find_xrdp_glamor_render_node")
    def test_falls_back_when_no_supported_node_exists(
        self, mock_find, mock_ensure_group
    ):
        mock_find.return_value = None

        self.assertIsNone(_detect_xrdp_glamor_render_node("testuser"))
        mock_ensure_group.assert_not_called()


class TestValidateXrdpTlsCertificate(unittest.TestCase):
    @patch("desktop.xrdp_steps.inspect_xrdp_certificate_pair")
    def test_accepts_healthy_or_expiring_pair(self, mock_inspect):
        mock_inspect.return_value = XrdpCertificateHealth(
            "warning",
            "/etc/xrdp/cert.pem",
            "/etc/xrdp/key.pem",
            ("certificate expires soon",),
        )

        _validate_xrdp_tls_certificate()

    @patch("desktop.xrdp_steps.run")
    @patch("desktop.xrdp_steps.inspect_xrdp_certificate_pair")
    def test_rejects_unusable_pair(self, mock_inspect, mock_run):
        mock_inspect.return_value = XrdpCertificateHealth(
            "error",
            "/etc/xrdp/cert.pem",
            "/etc/xrdp/key.pem",
            ("private key is unreadable",),
        )

        with self.assertRaisesRegex(RuntimeError, "certificate validation failed"):
            _validate_xrdp_tls_certificate()

        mock_run.assert_called_once_with(
            "systemctl stop xrdp", check=False
        )


class TestXrdpFrontendIdentity(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.dropin = Path(directory) / "xrdp.service.d" / "90-basaltwater-frontend.conf"
        self.enterContext(patch("desktop.xrdp_steps._XRDP_FRONTEND_DROPIN", self.dropin))
        self.run = self.enterContext(patch("desktop.xrdp_steps.run"))

    def test_installs_and_loads_the_frontend_identity_on_rerun(self):
        commands = [
            call(["dpkg", "--compare-versions", "0.10.7-1", "ge", "0.10.5"], check=False),
            call(["systemctl", "daemon-reload"]),
            call(["systemctl", "show", "--property=User,Group", "xrdp.service"], capture_output=True),
        ]
        self.run.return_value = Mock(returncode=0, stdout="Group=xrdp\nUser=xrdp\n")

        _configure_xrdp_frontend_identity("0.10.7-1")
        _configure_xrdp_frontend_identity("0.10.7-1")

        self.assertEqual(self.dropin.read_text(), "# Managed by Basaltwater\n[Service]\nUser=xrdp\nGroup=xrdp\n")
        self.assertEqual(self.run.call_args_list, commands * 2)

    def test_reports_an_override_that_changes_the_effective_identity(self):
        self.run.return_value = Mock(returncode=0, stdout="Group=custom\nUser=xrdp\n")

        with self.assertRaisesRegex(RuntimeError, "conflicting overrides"):
            _configure_xrdp_frontend_identity("0.10.7-1")

    def test_legacy_xrdp_removes_the_managed_dropin(self):
        self.dropin.parent.mkdir()
        self.dropin.write_text("# Managed by Basaltwater\n[Service]\nUser=xrdp\nGroup=xrdp\n")
        self.run.return_value = Mock(returncode=1)

        _configure_xrdp_frontend_identity("0.10.1-3")
        _configure_xrdp_frontend_identity("0.10.1-3")

        compare = call(["dpkg", "--compare-versions", "0.10.1-3", "ge", "0.10.5"], check=False)
        self.assertFalse(self.dropin.exists())
        self.assertEqual(self.run.call_args_list, [compare, call(["systemctl", "daemon-reload"]), compare])

    def test_preserves_an_administrators_dropin(self):
        self.dropin.parent.mkdir()
        self.dropin.write_text("[Service]\nUser=custom\n")
        self.run.return_value = Mock(returncode=0)

        with self.assertRaisesRegex(RuntimeError, "Custom xrdp unit drop-in"):
            _configure_xrdp_frontend_identity("0.10.7-1")

        self.assertEqual(self.dropin.read_text(), "[Service]\nUser=custom\n")
        self.run.assert_called_once()


class TestInstallXrdp(unittest.TestCase):
    @patch('desktop.xrdp_steps.run')
    @patch('desktop.xrdp_steps.os.remove')
    @patch('desktop.xrdp_steps.os.path.exists', return_value=True)
    def test_removes_legacy_socket_environment(self, _exists, mock_remove, mock_run):
        _remove_legacy_xrdp_socket_environment()

        self.assertEqual(mock_remove.call_count, 2)
        mock_run.assert_called_once_with("systemctl daemon-reload")

    """Test XRDP installation and configuration."""

    def setUp(self):
        self.desktop_idle = self.enterContext(patch("desktop.xrdp_steps.assert_desktop_idle"))
        self.enterContext(patch("desktop.xrdp_steps.install_session_runtime"))
        self.enterContext(patch("desktop.xrdp_steps._require_peer_authenticated_sesrun", return_value="0.10.7-1"))
        self.frontend_identity = self.enterContext(patch("desktop.xrdp_steps._configure_xrdp_frontend_identity"))
        self.verify_listener = self.enterContext(patch("desktop.xrdp_steps._verify_xrdp_listener"))
        source_patcher = patch("desktop.xrdp_steps.get_os_id", return_value="")
        self.addCleanup(source_patcher.stop)
        source_patcher.start()
        self.enterContext(patch("desktop.xrdp_steps.get_debian_codename", return_value="trixie"))
        self.backports = self.enterContext(patch("desktop.xrdp_steps.configure_xrdp_backports", return_value=False))
        self.enterContext(patch("desktop.xrdp_steps._xrdp_package_needs_upgrade", return_value=False))
        certificate_patcher = patch(
            "desktop.xrdp_steps._validate_xrdp_tls_certificate"
        )
        self.addCleanup(certificate_patcher.stop)
        certificate_patcher.start()
        package_patcher = patch(
            "desktop.xrdp_steps.is_package_installed",
            return_value=True,
        )
        self.addCleanup(package_patcher.stop)
        package_patcher.start()
        missing_patcher = patch(
            "desktop.xrdp_steps.missing_packages",
            return_value=[],
        )
        self.addCleanup(missing_patcher.stop)
        missing_patcher.start()
        home_patcher = patch(
            "desktop.xrdp_steps.get_user_home",
            return_value="/home/testuser",
        )
        self.addCleanup(home_patcher.stop)
        home_patcher.start()
        glamor_patcher = patch(
            "desktop.xrdp_steps._detect_xrdp_glamor_render_node",
            return_value=None,
        )
        self.addCleanup(glamor_patcher.stop)
        glamor_patcher.start()

    @patch("desktop.xrdp_steps.run")
    def test_fails_when_xrdp_package_install_fails(self, mock_run):
        with patch("desktop.xrdp_steps.is_package_installed", return_value=False):
            mock_run.return_value = Mock(returncode=100, stdout="", stderr="apt failed")
            config = SetupConfig(
                host="test.example.com",
                username="testuser",
                system_type="workstation_dev",
                desktop="xfce",
            )

            with self.assertRaisesRegex(RuntimeError, "xRDP package installation failed"):
                install_xrdp(config)

    @patch('desktop.xrdp_steps.run')
    @patch('desktop.xrdp_steps.os.path.exists')
    @patch('desktop.xrdp_steps.os.makedirs')
    @patch('builtins.open', new_callable=unittest.mock.mock_open)
    @patch('desktop.xrdp_steps.is_service_active')
    def test_installs_required_packages(self, mock_is_active, mock_open, mock_makedirs, mock_exists, mock_run):
        """Should install xrdp, xorgxrdp, and utilities when missing."""
        mock_exists.return_value = True
        mock_is_active.return_value = True
        mock_run.return_value = Mock(returncode=0, stdout="", stderr="")
        with (
            patch('desktop.xrdp_steps.is_package_installed', side_effect=[False, True]),
            patch('desktop.xrdp_steps.missing_packages', side_effect=[
                ["xrdp", "xorgxrdp", "dbus-x11", "x11-xserver-utils", "x11-utils", "xdotool", "scrot", "fuse3"],
                [],
            ]),
        ):
            config = SetupConfig(
                host="test.example.com",
                username="testuser",
                system_type="workstation_dev",
                desktop="xfce"
            )

            install_xrdp(config)

        install_calls = [c for c in mock_run.call_args_list if 'apt-get ' in str(c) and ' install ' in str(c)]
        self.assertGreater(len(install_calls), 0)
        self.assertIn("--no-upgrade xserver-xorg-core", str(install_calls[0]))
        self.assertIn("xrdp", str(install_calls[1]))
        self.assertIn("xorgxrdp", str(install_calls[1]))
        self.assertIn("dbus-x11", str(install_calls[1]))
        self.assertIn("fuse3", str(install_calls[1]))

    def test_adds_missing_fuse3_when_either_file_transfer_channel_is_enabled(self):
        for clipboard, drives, packages in (
            (True, False, ("fuse3",)),
            (False, True, ("fuse3",)),
            (False, False, ("xrdp", "xorgxrdp")),
        ):
            with (
                self.subTest(clipboard=clipboard, drives=drives),
                patch("desktop.xrdp_steps.get_os_id", return_value="debian"),
                patch("desktop.xrdp_steps._xrdp_package_needs_upgrade", return_value=not (clipboard or drives)),
                patch("desktop.xrdp_steps.is_package_installed", side_effect=lambda package: package != "fuse3"),
                patch("desktop.xrdp_steps.missing_packages", side_effect=lambda pkgs: [p for p in pkgs if p == "fuse3"]),
                patch("desktop.xrdp_steps.run", return_value=Mock(returncode=0)),
                patch("desktop.xrdp_steps._install_xrdp_packages",
                      side_effect=RuntimeError("reached XRDP transaction")) as install,
            ):
                config = SetupConfig(host="vm", username="testuser", system_type="workstation_dev",
                                     rdp_clipboard=clipboard, rdp_drive_redirection=drives)
                with self.assertRaisesRegex(RuntimeError, "reached XRDP transaction"):
                    install_xrdp(config)
                install.assert_called_once_with(packages, minimum_versions=_XRDP_BACKPORTS_MINIMUM)

    @patch("desktop.xrdp_steps.run", return_value=Mock(returncode=0, stdout="enabled\n", stderr=""))
    @patch("desktop.xrdp_steps.os.path.exists", return_value=True)
    @patch("desktop.xrdp_steps.os.makedirs")
    @patch("builtins.open", new_callable=unittest.mock.mock_open)
    def test_debian_rerun_skips_xrdp_apt_transaction_and_enable_when_current(
        self, _open, _makedirs, _exists, mock_run,
    ):
        with (
            patch("desktop.xrdp_steps.get_os_id", return_value="debian"),
            patch("desktop.xrdp_steps._install_xrdp_packages") as install,
        ):
            config = SetupConfig(host="vm", username="testuser", system_type="workstation_dev", desktop="xfce")
            install_xrdp(config)
        install.assert_not_called()
        commands = [call.args[0] for call in mock_run.call_args_list]
        self.assertNotIn("systemctl enable xrdp-sesman", commands)
        self.assertNotIn("systemctl enable xrdp", commands)

    @patch("desktop.xrdp_steps._install_xrdp_packages", side_effect=RuntimeError("reached XRDP transaction"))
    @patch("desktop.xrdp_steps.run")
    def test_missing_xserver_is_installed_before_the_guarded_transaction(self, mock_run, install):
        order = []
        installed = set()

        def prerequisite(*_args, **_kwargs):
            order.append('prerequisite')
            installed.add('xserver-xorg-core')
            return Mock(returncode=0)

        mock_run.side_effect = prerequisite

        def transaction(_packages):
            order.append('XRDP')
            raise RuntimeError('reached XRDP transaction')

        install.side_effect = transaction
        with (
            patch('desktop.xrdp_steps.is_package_installed', side_effect=installed.__contains__),
            patch('desktop.xrdp_steps.missing_packages', side_effect=lambda pkgs: [p for p in pkgs if p not in installed]),
        ):
            with self.assertRaisesRegex(RuntimeError, 'reached XRDP transaction'):
                install_xrdp(SetupConfig(host='vm', username='testuser', system_type='workstation_dev'))
        self.assertEqual(order, ['prerequisite', 'XRDP'])
        command = mock_run.call_args.args[0]
        self.assertIn('--no-upgrade xserver-xorg-core', command)
        self.assertIn('--no-remove', command)
        self.assertNotIn('/sid', command)
        self.assertNotIn('-t sid', command)

    @patch("desktop.xrdp_steps._install_xrdp_packages", side_effect=RuntimeError("reached XRDP transaction"))
    @patch("desktop.xrdp_steps.run")
    def test_existing_xserver_is_preserved_before_package_refresh(self, mock_run, install):
        with self.assertRaisesRegex(RuntimeError, 'reached XRDP transaction'):
            install_xrdp(SetupConfig(host='vm', username='testuser', system_type='workstation_dev', refresh_packages=True))
        mock_run.assert_not_called()
        self.assertNotIn('xserver-xorg-core', install.call_args.args[0])

    @patch("desktop.xrdp_steps._install_xrdp_packages")
    @patch("desktop.xrdp_steps.is_package_installed", return_value=False)
    @patch("desktop.xrdp_steps.run")
    def test_failed_or_incomplete_xserver_install_stops_before_xrdp(self, mock_run, installed, install):
        for status in (100, 0):
            with self.subTest(status=status):
                mock_run.return_value = Mock(returncode=status)
                with self.assertRaisesRegex(RuntimeError, 'required Xorg server'):
                    install_xrdp(SetupConfig(host='vm', username='testuser', system_type='workstation_dev'))
        install.assert_not_called()

    @patch("desktop.xrdp_steps.run")
    def test_install_handles_modified_package_conffiles(self, mock_run):
        """Package upgrades must not prompt for basaltwater-managed files."""
        mock_run.side_effect = [
            Mock(returncode=0, stdout="Inst xrdp (0.10.6.1-2 Debian:unstable)", stderr=""),
            Mock(returncode=0, stdout="", stderr=""),
        ]

        _install_xrdp_packages(("xrdp", "xorgxrdp"))

        commands = [call.args[0] for call in mock_run.call_args_list]
        for command in commands:
            self.assertIn("Dpkg::Options::=--force-confdef", command)
            self.assertIn("Dpkg::Options::=--force-confold", command)

    @patch("desktop.xrdp_steps.get_os_id", return_value="debian")
    @patch("desktop.xrdp_steps.run")
    @patch("desktop.xrdp_steps._install_xrdp_packages", side_effect=RuntimeError("reached XRDP transaction"))
    def test_existing_xrdp_checks_backports_on_first_setup_after_migration(self, install, mock_run, _os_id):
        self.backports.return_value = True
        mock_run.return_value = Mock(returncode=0)
        config = SetupConfig(host="vm", username="testuser", system_type="workstation_dev")
        with self.assertRaisesRegex(RuntimeError, "reached XRDP transaction"):
            install_xrdp(config)
        self.backports.assert_called_once_with()
        self.assertEqual(mock_run.call_args.args[0][:3], ["apt-get", "update", "-qq"])
        install.assert_called_once_with(("xrdp", "xorgxrdp"), minimum_versions=_XRDP_BACKPORTS_MINIMUM)

    @patch("desktop.xrdp_steps.get_os_id", return_value="debian")
    @patch("desktop.xrdp_steps.os.path.isfile", return_value=True)
    @patch("desktop.xrdp_steps.run")
    @patch("desktop.xrdp_steps._install_xrdp_packages", side_effect=RuntimeError("reached XRDP transaction"))
    def test_backports_update_is_scoped_when_managed_sources_file_exists(self, install, mock_run, _isfile, _os_id):
        self.backports.return_value = True
        mock_run.return_value = Mock(returncode=0)
        config = SetupConfig(host="vm", username="testuser", system_type="workstation_dev")
        with self.assertRaisesRegex(RuntimeError, "reached XRDP transaction"):
            install_xrdp(config)
        cmd = mock_run.call_args.args[0]
        self.assertEqual(cmd[:3], ["apt-get", "update", "-qq"])
        self.assertIn("Dir::Etc::sourcelist=/etc/apt/sources.list.d/basaltwater-xrdp.sources", cmd)
        self.assertIn("Dir::Etc::sourceparts=-", cmd)
        self.assertIn("--no-list-cleanup", cmd)
        install.assert_called_once_with(("xrdp", "xorgxrdp"), minimum_versions=_XRDP_BACKPORTS_MINIMUM)

    @patch("desktop.xrdp_steps.run")
    def test_affected_candidates_are_rejected_before_install(self, mock_run):
        for version in ("0.10.1-3.1+deb13u2", "0.10.7-1~bpo13+1"):
            with self.subTest(version=version):
                mock_run.reset_mock()
                mock_run.side_effect = [
                    Mock(returncode=0, stdout=f"Inst xrdp ({version} Debian [amd64])"),
                    Mock(returncode=1),
                ]
                with self.assertRaisesRegex(RuntimeError, "xrdp requires version 0.10.8"):
                    _install_xrdp_packages(("xrdp",), minimum_versions=_XRDP_BACKPORTS_MINIMUM)
                self.assertEqual(mock_run.call_count, 2)
                mock_run.assert_called_with(["dpkg", "--compare-versions", version, "ge", "0.10.8"], check=False)

    @patch("desktop.xrdp_steps.run")
    def test_core_upgrade_guard_handles_architecture_suffix(self, mock_run):
        for package, change in (
            ('libc6:amd64', '(2.43 Debian:unstable)'),
            ('xserver-xorg-core', '(2:21.1.16 Debian:stable)'),
            ('xserver-xorg-core', '[2:21.1.16] (2:21.1.99 Debian:unstable)'),
            ('linux-image-amd64', '(6.99 Debian:unstable)'),
        ):
            with self.subTest(package=package, change=change):
                mock_run.reset_mock()
                mock_run.return_value = Mock(returncode=0, stdout=f'Inst {package} {change}')
                with self.assertRaisesRegex(RuntimeError, 'core packages: ' + package.split(':')[0]):
                    _install_xrdp_packages(("xrdp",))
                self.assertEqual(mock_run.call_count, 1)


    @patch('desktop.xrdp_steps.run')
    @patch('desktop.xrdp_steps.os.path.exists')
    @patch('desktop.xrdp_steps.os.makedirs')
    @patch('builtins.open', new_callable=unittest.mock.mock_open)
    @patch('desktop.xrdp_steps.is_service_active')
    def test_creates_xwrapper_config(self, mock_is_active, mock_open_func, mock_makedirs, mock_exists, mock_run):
        """Should create /etc/X11/Xwrapper.config with correct content."""
        mock_exists.return_value = True
        mock_is_active.return_value = True
        mock_run.return_value = Mock(returncode=0, stdout="", stderr="")
        
        config = SetupConfig(
            host="test.example.com",
            username="testuser",
            system_type="workstation_dev",
            desktop="xfce"
        )
        
        install_xrdp(config)
        
        # Check that Xwrapper.config was written
        write_calls = [c for c in mock_open_func().write.call_args_list]
        xwrapper_content = ''.join([str(c[0][0]) for c in write_calls if c[0]])
        
        self.assertIn("allowed_users=anybody", xwrapper_content)
        self.assertIn("needs_root_rights=no", xwrapper_content)

    @patch('desktop.xrdp_steps.run')
    @patch('desktop.xrdp_steps.os.path.exists')
    @patch('desktop.xrdp_steps.os.makedirs')
    @patch('builtins.open', new_callable=unittest.mock.mock_open)
    @patch('desktop.xrdp_steps.is_service_active')
    def test_creates_apparmor_compatible_xorg_log_directory(
        self, mock_is_active, mock_open_func, mock_makedirs, mock_exists, mock_run
    ):
        """Rootless Xorg should log in the path allowed by Debian AppArmor."""
        mock_exists.return_value = True
        mock_is_active.return_value = True
        mock_run.return_value = Mock(returncode=0, stdout="", stderr="")
        config = SetupConfig(
            host="test.example.com",
            username="testuser",
            system_type="workstation_dev",
            desktop="xfce",
        )

        install_xrdp(config)

        run_commands = [call.args[0] for call in mock_run.call_args_list]
        self.assertIn(
            "runuser -u testuser -- mkdir -p /home/testuser/.local/share/xorg",
            run_commands,
        )
        self.assertIn("runuser -u testuser -- chmod 700 /home/testuser/.local/share/xorg", run_commands)

    @patch('desktop.xrdp_steps.run')
    @patch('desktop.xrdp_steps.os.path.exists')
    @patch('desktop.xrdp_steps.os.makedirs')
    @patch('builtins.open', new_callable=unittest.mock.mock_open)
    @patch('desktop.xrdp_steps.is_service_active')
    def test_writes_sesman_ini(self, mock_is_active, mock_open_func, mock_makedirs, mock_exists, mock_run):
        """Should write sesman.ini with Xorg backend."""
        mock_exists.return_value = True
        mock_is_active.return_value = True
        mock_run.return_value = Mock(returncode=0, stdout="", stderr="")
        
        config = SetupConfig(
            host="test.example.com",
            username="testuser",
            system_type="workstation_dev",
            desktop="xfce"
        )
        
        install_xrdp(config)
        
        # Check that sesman.ini content was written
        write_calls = [c for c in mock_open_func().write.call_args_list]
        combined_content = ''.join([str(c[0][0]) for c in write_calls if c[0]])
        
        self.assertIn("[Xorg]", combined_content)
        self.assertIn("param=/usr/local/libexec/basaltwater-xrdp-Xorg", combined_content)
        
    @patch('desktop.xrdp_steps.run')
    @patch('desktop.xrdp_steps.os.path.exists')
    @patch('desktop.xrdp_steps.os.makedirs')
    @patch('builtins.open', new_callable=unittest.mock.mock_open)
    @patch('desktop.xrdp_steps.is_service_active')
    def test_creates_xorg_conf_with_correct_settings(self, mock_is_active, mock_open_func, mock_makedirs, mock_exists, mock_run):
        """X.Org config should have correct driver and screen size."""
        def exists_side_effect(path):
            if path == "/etc/X11/xrdp/xorg.conf.bak":
                return False
            return True

        mock_exists.side_effect = exists_side_effect
        mock_is_active.return_value = True
        mock_run.return_value = Mock(returncode=0, stdout="", stderr="")
        
        config = SetupConfig(
            host="test.example.com",
            username="testuser",
            system_type="workstation_dev",
            desktop="xfce"
        )
        
        install_xrdp(config)
        
        # Find the xorg.conf content
        write_calls = [c for c in mock_open_func().write.call_args_list]
        combined_content = ''.join([str(c[0][0]) for c in write_calls if c[0]])
        
        # Check for xrdpdev driver
        self.assertIn('Driver "xrdpdev"', combined_content)
        
        # Disable the driver's default render-node probe for software mode.
        self.assertIn('Option "DRMDevice" ""', combined_content)
        self.assertIn('owner /dev/shm/ rw,', combined_content)
        self.assertIn('owner /dev/shm/** rw,', combined_content)
        
        # Check for virtual screen size (updated for 4K support)
        self.assertIn('Virtual 3840 2160', combined_content)

        self.assertIn(
            'cp /etc/X11/xrdp/xorg.conf /etc/X11/xrdp/xorg.conf.bak',
            [call.args[0] for call in mock_run.call_args_list],
        )

    def test_generated_xorg_conf_has_managed_resize_settings(self):
        content = _generate_xorg_conf()

        self.assertIn('Driver "xrdpdev"', content)
        self.assertIn('Option "DRMDevice" ""', content)
        self.assertIn('Option "DefaultServerLayout" "X11 Server"', content)
        self.assertNotIn('UseGlamor', content)
        self.assertNotIn('SWCursor', content)
        self.assertIn('Modes "640x480" "800x600" "1024x768"', content)
        self.assertIn('Virtual 3840 2160', content)

    def test_generated_xorg_conf_enables_detected_glamor_node(self):
        content = _generate_xorg_conf("/dev/dri/renderD128")

        self.assertIn('Option "DRMDevice" "/dev/dri/renderD128"', content)
        self.assertIn('Option "DRI3" "1"', content)
        self.assertIn(
            'Option "DRMAllowList" "amdgpu i915 xe msm radeon"',
            content,
        )
        self.assertNotIn('Option "UseGlamor" "false"', content)

    def test_install_enables_glamor_for_detected_node(self):
        mock_file = unittest.mock.mock_open()
        config = SetupConfig(
            host="test.example.com",
            username="testuser",
            system_type="workstation_dev",
            desktop="xfce",
        )

        with (
            patch("desktop.xrdp_steps.run") as mock_run,
            patch("desktop.xrdp_steps.os.path.exists", return_value=True),
            patch("desktop.xrdp_steps.os.makedirs"),
            patch("builtins.open", mock_file),
            patch("desktop.xrdp_steps.is_service_active", return_value=True),
            patch(
                "desktop.xrdp_steps._detect_xrdp_glamor_render_node",
                return_value=("/dev/dri/renderD128", "i915"),
            ),
        ):
            mock_run.return_value = Mock(returncode=0, stdout="", stderr="")
            install_xrdp(config)

        combined_content = "".join(
            str(call.args[0])
            for call in mock_file().write.call_args_list
            if call.args
        )
        self.assertIn('Option "DRMDevice" "/dev/dri/renderD128"', combined_content)
        self.assertIn('Option "DRI3" "1"', combined_content)
        self.assertIn("/dev/dri/renderD128 rw,", combined_content)

    @patch('desktop.xrdp_steps.run')
    @patch('desktop.xrdp_steps.os.path.exists')
    @patch('desktop.xrdp_steps.os.makedirs')
    @patch('builtins.open', new_callable=unittest.mock.mock_open, read_data='exec {SESSION_CMD}\n')
    @patch('desktop.xrdp_steps.is_service_active')
    def test_uses_lxqt_session_command(self, mock_is_active, mock_open_func, mock_makedirs, mock_exists, mock_run):
        """LXQt RDP sessions should start LXQt, not fall back to XFCE."""
        mock_exists.return_value = True
        mock_is_active.return_value = True
        mock_run.return_value = Mock(returncode=0, stdout="", stderr="")

        config = SetupConfig(
            host="test.example.com",
            username="testuser",
            system_type="workstation_dev",
            desktop="lxqt"
        )

        install_xrdp(config)

        write_calls = [c for c in mock_open_func().write.call_args_list]
        combined_content = ''.join([str(c[0][0]) for c in write_calls if c[0]])
        self.assertIn("DefaultWindowManager=/etc/xrdp/basaltwater-startwm.sh", combined_content)
        from desktop.session_runtime import SESSION_COMMANDS
        self.assertEqual(SESSION_COMMANDS[config.desktop], ["startlxqt"])
        
    @patch('desktop.xrdp_steps.run')
    @patch('desktop.xrdp_steps.os.path.exists')
    @patch('desktop.xrdp_steps.os.makedirs')
    @patch('builtins.open', new_callable=unittest.mock.mock_open)
    @patch('desktop.xrdp_steps.is_service_active')
    def test_does_not_grant_gpu_groups_for_software_xrdp(self, mock_is_active, mock_open_func, mock_makedirs, mock_exists, mock_run):
        """The xrdpdev software path does not require DRM device access."""
        mock_exists.return_value = True
        mock_is_active.return_value = True
        mock_run.return_value = Mock(returncode=0, stdout="", stderr="")
        
        config = SetupConfig(
            host="test.example.com",
            username="testuser",
            system_type="workstation_dev",
            desktop="xfce"
        )
        
        install_xrdp(config)
        
        run_commands = [call.args[0] for call in mock_run.call_args_list]
        self.assertFalse(any("usermod" in command for command in run_commands))
        self.assertFalse(any("group video" in command for command in run_commands))
        self.assertFalse(any("group render" in command for command in run_commands))

    @patch('desktop.xrdp_steps.run')
    @patch('desktop.xrdp_steps.os.path.exists')
    @patch('desktop.xrdp_steps.os.makedirs')
    @patch('builtins.open', new_callable=unittest.mock.mock_open)
    def test_restarts_both_xrdp_services_after_checking_desktop_is_idle(self, _open, _mkdir, mock_exists, mock_run):
        mock_exists.return_value = True
        mock_run.return_value = Mock(returncode=0, stdout="", stderr="")

        config = SetupConfig(
            host="test.example.com",
            username="testuser",
            system_type="workstation_dev",
            desktop="xfce"
        )

        operations = Mock()
        operations.attach_mock(self.desktop_idle, "desktop_idle")
        operations.attach_mock(self.frontend_identity, "identity")
        operations.attach_mock(mock_run, "run")
        operations.attach_mock(self.verify_listener, "verify")

        install_xrdp(config)

        self.assertEqual(operations.mock_calls[0], call.desktop_idle(config))
        self.assertEqual(operations.mock_calls[-6:], [
            call.identity("0.10.7-1"),
            call.run("systemctl restart xrdp-sesman"),
            call.run("systemctl restart xrdp"),
            call.verify(config),
            call.run("systemctl is-enabled xrdp", check=False, capture_output=True),
            call.run("systemctl enable xrdp"),
        ])

    @patch("desktop.xrdp_steps.run", return_value=Mock(returncode=0))
    @patch("desktop.xrdp_steps.os.path.exists", return_value=False)
    @patch("desktop.xrdp_steps.os.makedirs")
    @patch("builtins.open", new_callable=unittest.mock.mock_open)
    def test_configure_identity_failure_disables_the_frontend(self, _open, _mkdir, _exists, mock_run):
        self.frontend_identity.side_effect = RuntimeError("conflicting overrides")
        config = SetupConfig(host="vm", username="testuser", system_type="workstation_dev", desktop="xfce")

        with self.assertRaisesRegex(RuntimeError, "conflicting overrides"):
            install_xrdp(config)

        mock_run.assert_called_with("systemctl disable --now xrdp", check=False)
        self.assertNotIn(call("systemctl restart xrdp"), mock_run.call_args_list)
        self.verify_listener.assert_not_called()


class TestInstallDesktop(unittest.TestCase):
    @patch('desktop.session_steps.configure_session_service')
    @patch('desktop.session_steps.assert_desktop_idle')
    @patch('desktop.session_steps.pwd.getpwnam', return_value=Mock(pw_uid=1000))
    @patch('desktop.session_steps.run', return_value=Mock(returncode=0))
    @patch('desktop.session_steps.missing_packages')
    def test_missing_xdg_utils_blocks_runtime_publication(self, missing, mock_run, _account, _idle, service):
        missing.side_effect = [
            ['wmctrl', 'xdg-utils', 'python3-tk', 'python3-gi', 'gir1.2-gtk-3.0', 'gir1.2-atspi-2.0', 'at-spi2-core'],
            ['xdg-utils'],
        ]
        with self.assertRaisesRegex(RuntimeError, 'require xdg-utils'):
            install_session_runtime(SetupConfig(host='vm', username='testuser', system_type='workstation_dev'))
        service.assert_not_called()
        mock_run.assert_called_once_with(
            ['apt-get', '-o', 'DPkg::Lock::Timeout=300', 'install', '-y', '-qq', '--no-install-recommends',
             'wmctrl', 'xdg-utils', 'python3-tk', 'python3-gi', 'gir1.2-gtk-3.0', 'gir1.2-atspi-2.0', 'at-spi2-core'],
            check=False,
        )

    @patch("desktop.desktop_environment_steps.install_package", return_value=False)
    @patch("desktop.desktop_environment_steps.is_package_installed", return_value=False)
    def test_fails_when_desktop_package_install_fails(self, _mock_installed, _mock_install):
        config = SetupConfig(
            host="test.example.com",
            username="testuser",
            system_type="workstation_dev",
            desktop="xfce",
        )

        with self.assertRaisesRegex(RuntimeError, "desktop installation failed"):
            install_desktop(config)


class TestHardenXrdp(unittest.TestCase):
    """Test XRDP hardening."""
    
    @patch('desktop.xrdp_steps.run')
    @patch('desktop.xrdp_steps.os.path.exists')
    @patch('desktop.xrdp_steps.is_service_active')
    def test_skips_if_xrdp_not_installed(self, mock_is_active, mock_exists, mock_run):
        """Should skip if xrdp.ini doesn't exist."""
        mock_exists.return_value = False
        
        config = SetupConfig(
            host="test.example.com",
            username="testuser",
            system_type="workstation_dev"
        )
        
        harden_xrdp(config)
        
        # Should not call systemctl restart
        restart_calls = [c for c in mock_run.call_args_list if 'restart' in str(c)]
        self.assertEqual(len(restart_calls), 0)
        
    @patch('desktop.xrdp_steps.run')
    @patch('desktop.xrdp_steps.os.path.exists')
    @patch('desktop.xrdp_steps.is_service_active')
    def test_refreshes_xrdp_services_when_ssl_cert_membership_changes(self, mock_is_active, mock_exists, mock_run):
        """Should refresh xrdp services if ssl-cert access changes."""
        mock_exists.return_value = True
        mock_is_active.return_value = True
        membership_results = iter([1, 0])

        def run_side_effect(cmd, **kwargs):
            if cmd.startswith("id -nG xrdp"):
                return Mock(returncode=next(membership_results), stdout="", stderr="")
            return Mock(returncode=0, stdout="", stderr="")

        mock_run.side_effect = run_side_effect
        
        config = SetupConfig(
            host="test.example.com",
            username="testuser",
            system_type="workstation_dev"
        )
        
        harden_xrdp(config)
        
        run_commands = [call.args[0] for call in mock_run.call_args_list]
        self.assertIn("getent group ssl-cert && adduser xrdp ssl-cert", run_commands)
        self.assertIn("systemctl reload-or-restart xrdp", run_commands)
        self.assertFalse(any("xrdp-sesman" in command for command in run_commands))

    @patch('desktop.xrdp_steps.run')
    @patch('desktop.xrdp_steps.os.path.exists')
    @patch('desktop.xrdp_steps.is_service_active')
    def test_skips_service_refresh_when_already_hardened(self, mock_is_active, mock_exists, mock_run):
        """Should skip reloading active services when ssl-cert access already exists."""
        mock_exists.return_value = True
        mock_is_active.return_value = True
        mock_run.return_value = Mock(returncode=0, stdout="", stderr="")

        config = SetupConfig(
            host="test.example.com",
            username="testuser",
            system_type="workstation_dev"
        )

        harden_xrdp(config)

        run_commands = [call.args[0] for call in mock_run.call_args_list]
        self.assertFalse(any("reload-or-restart" in command for command in run_commands))
        self.assertFalse(any(command.startswith("systemctl start ") for command in run_commands))

    @patch('desktop.xrdp_steps.run')
    @patch('desktop.xrdp_steps.os.path.exists')
    @patch('desktop.xrdp_steps.is_service_active')
    def test_skips_service_refresh_when_ssl_cert_add_fails(self, mock_is_active, mock_exists, mock_run):
        """Should not refresh running services if ssl-cert membership was not changed."""
        mock_exists.return_value = True
        mock_is_active.return_value = True

        def run_side_effect(cmd, **kwargs):
            if cmd.startswith("id -nG xrdp"):
                return Mock(returncode=1, stdout="", stderr="")
            if cmd == "getent group ssl-cert && adduser xrdp ssl-cert":
                return Mock(returncode=1, stdout="", stderr="permission denied")
            return Mock(returncode=0, stdout="", stderr="")

        mock_run.side_effect = run_side_effect

        config = SetupConfig(
            host="test.example.com",
            username="testuser",
            system_type="workstation_dev"
        )

        harden_xrdp(config)

        run_commands = [call.args[0] for call in mock_run.call_args_list]
        self.assertIn("getent group ssl-cert && adduser xrdp ssl-cert", run_commands)
        self.assertFalse(any("reload-or-restart" in command for command in run_commands))
        self.assertFalse(any(command.startswith("systemctl start ") for command in run_commands))


class TestConfigureXfceForRdp(unittest.TestCase):
    def setUp(self):
        from desktop import desktop_environment_steps as steps

        for name in ("apply_home_settings", "remove_legacy_pm_stub", "run"):
            patcher = patch.object(steps, name)
            setattr(self, name, patcher.start())
            self.addCleanup(patcher.stop)
        self.run.return_value = SimpleNamespace(returncode=0)
        self.enterContext(patch.object(steps.pwd, "getpwnam", return_value=SimpleNamespace(pw_uid=4321)))
        self.bus = self.enterContext(patch.object(steps.os.path, "exists", return_value=True))
        patcher = patch.object(steps.glob, "glob", side_effect=[
            ["/usr/lib/aarch64-linux-gnu/xfce4/notifyd/xfce4-notifyd"], [],
        ])
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_applies_only_managed_rdp_preferences_as_desktop_owner(self):
        configure_xfce_for_rdp(SetupConfig(host="vm", username="testuser", system_type="agent_workstation"))
        username, edits = self.apply_home_settings.call_args.args
        self.assertEqual(username, "testuser")
        settings = {path: (action, content) for action, path, content in edits}
        notify = settings[".config/autostart/xfce4-notifyd.desktop"][1]
        self.assertIn("Exec=/usr/lib/aarch64-linux-gnu/xfce4/notifyd/xfce4-notifyd", notify)
        self.assertNotIn("systemctl --user", notify)
        action, condition = settings[".config/systemd/user/xfce4-notifyd.service.d/basaltwater.conf"]
        self.assertEqual(action, "write")
        self.assertIn("[Unit]\nConditionEnvironment=DISPLAY\n", condition)
        self.assertIn("Hidden=true", settings[".config/autostart/light-locker.desktop"][1])
        channels = ".config/xfce4/xfconf/xfce-perchannel-xml"
        action, power = settings[f"{channels}/xfce4-power-manager.xml"]
        self.assertEqual(action, "merge-xfce")
        self.assertIn('name="dpms-enabled" type="bool" value="false"', power)
        for path in (".config/autostart/xfsettingsd.desktop", f"{channels}/displays.xml"):
            self.assertEqual(settings[path][0], "retire")
        self.remove_legacy_pm_stub.assert_called_once_with()

    def test_reloads_the_notification_service_only_in_a_running_user_manager(self):
        config = SetupConfig(host="vm", username="testuser", system_type="agent_workstation")
        configure_xfce_for_rdp(config)
        commands = [call_.args[0] for call_ in self.run.call_args_list]
        for command in commands:
            self.assertEqual(command[:4], ["runuser", "-u", "testuser", "--"])
            self.assertIn("XDG_RUNTIME_DIR=/run/user/4321", command)
        self.assertEqual([command[command.index("--user") + 1:] for command in commands],
                         [["daemon-reload"], ["reset-failed", "xfce4-notifyd*"]])
        self.bus.assert_called_once_with("/run/user/4321/bus")

    def test_a_refused_or_absent_user_manager_does_not_fail_setup(self):
        from desktop import desktop_environment_steps as steps

        self.run.return_value = SimpleNamespace(returncode=1)
        with patch("builtins.print") as messages:
            steps._reload_notification_service("testuser")
        self.run.assert_called_once()
        self.assertIn("after the next reboot", messages.call_args.args[0])
        self.run.reset_mock()
        self.bus.return_value = False
        steps._reload_notification_service("testuser")
        self.run.assert_not_called()

    def test_skips_non_xfce_desktop(self):
        configure_xfce_for_rdp(SetupConfig(host="vm", username="testuser",
                                          system_type="workstation_dev", desktop="i3"))
        self.apply_home_settings.assert_not_called()
        self.remove_legacy_pm_stub.assert_not_called()


if __name__ == '__main__':
    unittest.main()

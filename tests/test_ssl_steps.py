"""Tests for web.ssl_steps certificate state handling."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from lib.remote_utils import CommandExecutionError
from web.ssl_steps import install_certbot, obtain_letsencrypt_certificate, setup_certificate_renewal


@patch("web.ssl_steps.run")
@patch("web.ssl_steps.missing_packages")
class TestInstallCertbot(unittest.TestCase):
    def test_installed_bundle_does_not_require_apt_indexes(self, probe, command):
        probe.return_value = []
        install_certbot()
        probe.assert_called_once_with(("certbot", "python3-certbot-nginx"))
        command.assert_not_called()

    def test_installs_and_verifies_missing_plugin(self, probe, command):
        probe.side_effect = [["python3-certbot-nginx"], []]
        install_certbot()
        refresh, install = command.call_args_list
        self.assertIn("APT::Update::Error-Mode=any", refresh.args[0])
        self.assertEqual(install.args[0][-2:], ["-qq", "python3-certbot-nginx"])
        self.assertEqual(probe.call_count, 2)

    def test_index_failure_stops_before_installation(self, probe, command):
        probe.return_value = ["certbot", "python3-certbot-nginx"]
        command.side_effect = CommandExecutionError("apt-get update", 100)
        with self.assertRaises(CommandExecutionError):
            install_certbot()
        command.assert_called_once()
        probe.assert_called_once()

    def test_missing_packages_after_apt_fail_setup(self, probe, command):
        probe.return_value = ["python3-certbot-nginx"]
        with self.assertRaisesRegex(RuntimeError, "still missing .*python3-certbot-nginx"):
            install_certbot()


class TestObtainLetsEncryptCertificate(unittest.TestCase):
    @patch("web.ssl_steps._certificate_is_usable", return_value=True)
    @patch("web.ssl_steps.run")
    @patch("web.ssl_steps.os.path.exists", side_effect=[True, True])
    def test_complete_existing_certificate_is_reused(
        self,
        _mock_exists,
        mock_run,
        _mock_usable,
    ):
        self.assertTrue(obtain_letsencrypt_certificate(["example.com"], cert_name="example.com"))
        mock_run.assert_not_called()

    @patch("web.ssl_steps.run")
    @patch("web.ssl_steps.os.path.exists", side_effect=[True, False, True])
    def test_incomplete_existing_certificate_attempts_replacement(self, _mock_exists, mock_run):
        mock_run.return_value = SimpleNamespace(returncode=1)
        self.assertFalse(obtain_letsencrypt_certificate(["example.com"], cert_name="example.com"))
        mock_run.assert_called()


class TestCertificateRenewal(unittest.TestCase):
    def test_installs_nginx_reload_deploy_hook(self):
        with tempfile.TemporaryDirectory() as directory:
            hook = os.path.join(directory, "reload-nginx")
            completed = SimpleNamespace(returncode=0)
            with (
                patch("web.ssl_steps.CERTBOT_NGINX_DEPLOY_HOOK", hook),
                patch("web.ssl_steps.run", return_value=completed),
            ):
                setup_certificate_renewal()

            with open(hook, encoding="utf-8") as source:
                content = source.read()
            self.assertIn("/usr/sbin/nginx -t", content)
            self.assertIn("systemctl reload nginx", content)
            self.assertEqual(os.stat(hook).st_mode & 0o777, 0o755)


if __name__ == "__main__":
    unittest.main()

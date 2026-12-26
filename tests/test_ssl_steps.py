"""Tests for web.ssl_steps certificate state handling."""

from __future__ import annotations

import os
import shlex
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from lib.remote_utils import CommandExecutionError
from web.ssl_steps import (
    create_domain_cert_links, install_certbot, obtain_letsencrypt_certificate, setup_certificate_renewal,
    setup_ssl_for_deployments,
)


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


class TestLetsEncryptCertificateFiles(unittest.TestCase):
    def setUp(self):
        self.live = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch("web.ssl_steps.LETSENCRYPT_LIVE", self.live))

    @patch("web.ssl_steps.certificate_is_usable", return_value=True)
    @patch("web.ssl_steps.run")
    @patch("web.ssl_steps.os.path.exists", side_effect=[True, True])
    def test_complete_existing_certificate_is_reused(
        self,
        _mock_exists,
        mock_run,
        _mock_usable,
    ):
        mock_run.return_value = SimpleNamespace(returncode=0)
        self.assertTrue(obtain_letsencrypt_certificate(["example.com"], cert_name="example.com"))
        certificate = str(self.live / "example.com/fullchain.pem")
        mock_run.assert_called_once_with(["openssl", "verify", "-purpose", "sslserver", "-untrusted",
                                          certificate, certificate], check=False, capture_output=True)

    @patch("web.ssl_steps.certificate_is_usable", return_value=True)
    @patch("web.ssl_steps.os.path.exists", return_value=True)
    @patch("web.ssl_steps.run", return_value=SimpleNamespace(returncode=0))
    def test_dns_validation_needs_no_web_root_and_can_replace_a_valid_certificate(self, command, _exists, _usable):
        for replace in (False, True):
            command.reset_mock()
            self.assertTrue(obtain_letsencrypt_certificate(
                ["example.com"], dns_credentials="/private/dns credentials.ini", replace=replace))
            issued = [shlex.split(call.args[0]) for call in command.call_args_list if isinstance(call.args[0], str)]
            self.assertEqual(int(replace), len(issued))
        self.assertIn("--dns-cloudflare", issued[0])
        self.assertIn("/private/dns credentials.ini", issued[0])
        self.assertIn("--force-renewal", issued[0])
        self.assertNotIn("--webroot", issued[0])

    @patch("web.ssl_steps.run")
    @patch("web.ssl_steps.os.path.exists", side_effect=[True, False, True])
    def test_incomplete_existing_certificate_attempts_replacement(self, _mock_exists, mock_run):
        mock_run.return_value = SimpleNamespace(returncode=1)
        self.assertFalse(obtain_letsencrypt_certificate(["example.com"], cert_name="example.com"))
        mock_run.assert_called()

    @patch("web.ssl_steps.os.path.exists", return_value=True)
    @patch("web.ssl_steps.certificate_is_usable", return_value=True)
    @patch("web.ssl_steps.run")
    def test_untrusted_cached_chain_is_replaced_and_issued_chain_is_checked(self, command, usable, _exists):
        for trust_status in (0, 1):
            with self.subTest(trust_status=trust_status):
                command.reset_mock()
                usable.reset_mock()
                command.side_effect = [SimpleNamespace(returncode=code) for code in (1, 0, 0, trust_status)]
                self.assertEqual(obtain_letsencrypt_certificate(["example.com"]), trust_status == 0)
                reused_check, mkdir, certbot, issued_check = [call.args[0] for call in command.call_args_list]
                self.assertEqual(reused_check, issued_check)
                self.assertTrue(mkdir.startswith("mkdir "))
                self.assertIn("--force-renewal", certbot)
                self.assertEqual(usable.call_count, 2)

    def test_certificate_issuance_keeps_a_hostname_alias_in_use_until_verified(self):
        existing = self.live / "old.example.invalid"
        existing.mkdir()
        (existing / "fullchain.pem").write_text("old certificate")
        (existing / "privkey.pem").touch()
        alias = self.live / "app.example.invalid"
        alias.symlink_to(existing.name)
        unrelated = self.live / "unrelated.example.invalid"
        unrelated.symlink_to(alias.name)
        certificate_names = []
        certbot_succeeded = False

        def run(command, **_options):
            if command.startswith("mkdir "):
                return SimpleNamespace(returncode=0)
            args = shlex.split(command)
            name = args[args.index("--cert-name") + 1]
            self.assertTrue(name.startswith("basaltwater-"))
            certificate_names.append(name)
            self.assertEqual(alias.resolve(), existing)
            if certbot_succeeded:
                lineage = self.live / name
                lineage.mkdir()
                (lineage / "fullchain.pem").write_text("new certificate")
                (lineage / "privkey.pem").touch()
            return SimpleNamespace(returncode=0 if certbot_succeeded else 1)

        domains = [alias.name, "backend.example.invalid"]
        with (patch("web.ssl_steps.run", side_effect=run) as command,
              patch("web.ssl_steps._certificate_is_trusted",
                    side_effect=lambda cert, *_args: Path(cert).read_text() == "new certificate")):
            self.assertFalse(obtain_letsencrypt_certificate(domains))
            self.assertEqual(alias.resolve(), existing)
            certbot_succeeded = True
            self.assertTrue(obtain_letsencrypt_certificate(domains))
            command.reset_mock()
            self.assertTrue(obtain_letsencrypt_certificate(domains))
            command.assert_not_called()
        first_name, retry_name = certificate_names
        self.assertEqual(first_name, retry_name)
        self.assertEqual(alias.resolve(), self.live / first_name)
        self.assertEqual(unrelated.resolve(), existing)

    def test_deployment_links_replace_stale_aliases_and_preserve_separate_lineages(self):
        existing, lineage, separate = [self.live / name for name in ("old.example", "new.example", "separate.example")]
        for directory in (existing, lineage, separate):
            directory.mkdir()
        primary, stale, missing = [self.live / name for name in ("app.example", "stale.example", "missing.example")]
        primary.symlink_to(lineage.name)
        stale.symlink_to(existing.name)
        missing.symlink_to("deleted.example")
        domains = [path.name for path in (primary, stale, missing, separate)]

        create_domain_cert_links(domains, primary.name)

        self.assertEqual(stale.readlink(), Path(lineage.name))
        self.assertEqual(missing.readlink(), Path(lineage.name))
        self.assertTrue(separate.is_dir())
        self.assertFalse(separate.is_symlink())
        with patch("web.ssl_steps.rename_path_durable") as rename:
            create_domain_cert_links(domains, primary.name)
        rename.assert_not_called()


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

    def test_unchanged_hook_and_active_timer_skip_writes_and_enable(self):
        with tempfile.TemporaryDirectory() as directory:
            hook = os.path.join(directory, "reload-nginx")
            active_timer = SimpleNamespace(
                returncode=0,
                stdout="UnitFileState=enabled\nActiveState=active\n",
            )
            with (
                patch("web.ssl_steps.CERTBOT_NGINX_DEPLOY_HOOK", hook),
                patch("web.ssl_steps.run", return_value=SimpleNamespace(returncode=0)),
            ):
                setup_certificate_renewal()
            with (
                patch("web.ssl_steps.CERTBOT_NGINX_DEPLOY_HOOK", hook),
                patch("web.ssl_steps.write_text_atomic") as write_hook,
                patch("web.ssl_steps.run", return_value=active_timer) as runner,
            ):
                setup_certificate_renewal()
            write_hook.assert_not_called()
            runner.assert_called_once_with(
                "systemctl show certbot.timer --property=UnitFileState,ActiveState --no-pager",
                check=False,
                capture_output=True,
            )


class TestDeploymentHTTPS(unittest.TestCase):
    def test_routed_hosts_count_before_certificate_or_routing_changes(self):
        deployments = [{"domain": f"app-{number}.example.invalid"} for number in range(101)]
        with (patch("web.ssl_steps.obtain_letsencrypt_certificate") as obtain,
              patch("lib.nginx_config.create_nginx_sites_for_groups") as sites,
              self.assertRaisesRegex(RuntimeError, "101 names.*limit of 100")):
            setup_ssl_for_deployments(deployments)
        obtain.assert_not_called()
        sites.assert_not_called()

    def test_only_deployed_hosts_are_requested_and_checked(self):
        app = {"domain": "app.example.invalid", "path": "/", "backend_port": 3000, "frontend_port": 4000}
        api = {"domain": "backend.example.invalid", "path": "/", "backend_port": 8000}
        deployments = [app, api, {"domain": app["domain"], "path": "/docs"}, {"path": "/local"}]
        domains = [app["domain"], api["domain"]]
        with (patch("web.ssl_steps.obtain_letsencrypt_certificate", return_value=True) as obtain,
              patch("web.ssl_steps.create_domain_cert_links") as link,
              patch("web.ssl_steps._verify_deployment_certificates") as verify,
              patch("web.ssl_steps.setup_certificate_renewal"),
              patch("lib.nginx_config.create_nginx_sites_for_groups") as sites):
            setup_ssl_for_deployments(deployments)
        obtain.assert_called_once_with(domains, None, app["domain"])
        link.assert_called_once_with(domains, app["domain"])
        verify.assert_called_once_with(domains)
        self.assertEqual(list(sites.call_args.args[0]), [*domains, None])

    def test_missing_or_untrusted_coverage_prevents_routing_changes(self):
        for paths, code, message in (
            (("/etc/nginx/ssl/app.crt", "unused"), 0, "No usable"),
            (("/etc/letsencrypt/live/app.example.invalid/fullchain.pem", "unused"), 1, "Untrusted"),
        ):
            with (self.subTest(message=message),
                  patch("web.ssl_steps.obtain_letsencrypt_certificate", return_value=True),
                  patch("web.ssl_steps.create_domain_cert_links"),
                  patch("web.ssl_steps.get_ssl_cert_path", return_value=paths),
                  patch("web.ssl_steps.run", return_value=SimpleNamespace(returncode=code)),
                  patch("lib.nginx_config.create_nginx_sites_for_groups") as sites,
                  self.assertRaisesRegex(RuntimeError, message)):
                setup_ssl_for_deployments([{"domain": "app.example.invalid"}])
            sites.assert_not_called()


if __name__ == "__main__":
    unittest.main()

"""Tests for web/cloudflare_steps.py."""

from __future__ import annotations

import os
from pathlib import Path
import sys
import unittest
from types import SimpleNamespace
from tempfile import TemporaryDirectory
from unittest.mock import call, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from lib.config import SetupConfig
from plugins.post_setup import build_post_setup_steps
from web import cloudflare_steps
from web.cloudflare_steps import (
    configure_cloudflare_firewall,
    configure_nginx_for_cloudflare,
    install_cloudflared_service_helper,
    run_cloudflare_tunnel_setup,
)
from web.service_tools import setup_cloudflare_tunnel as tunnel_setup


def _make_config(antistatic_server: str | None = None) -> SetupConfig:
    return SetupConfig(
        host="example-host",
        username="alice",
        system_type="server_web",
        enable_cloudflare=True,
        antistatic_server=antistatic_server,
    )


class TestConfigureCloudflareFirewall(unittest.TestCase):
    def setUp(self):
        capability = patch("web.cloudflare_steps.can_manage_firewall", return_value=True)
        capability.start()
        self.addCleanup(capability.stop)
        self.enterContext(patch("web.cloudflare_firewall.verify_live_ufw_ingress"))

    @patch("web.cloudflare_steps.run")
    def test_domain_antistatic_keeps_stun_direct_access(self, mock_run):
        mock_run.return_value = SimpleNamespace(returncode=0, stdout="Status: active\nDefault: deny (incoming)\n")

        configure_cloudflare_firewall(_make_config("lobby.example.com"))

        mock_run.assert_has_calls(
            [
                call(
                    "systemctl is-active --quiet cloudflared",
                    check=False,
                    capture_output=True,
                ),
                call(["ufw", "status", "verbose"], check=False, capture_output=True),
                call(["ufw", "status", "numbered"], check=False, capture_output=True),
                call("ufw allow 3478/udp comment 'antistatic STUN'"),
            ]
        )
        commands = [call_args.args[0] for call_args in mock_run.call_args_list]
        self.assertNotIn("ufw allow 8080/tcp comment 'antistatic direct port'", commands)

    @patch("web.cloudflare_steps.run")
    def test_hostless_antistatic_keeps_direct_tcp_and_stun_access(self, mock_run):
        mock_run.return_value = SimpleNamespace(returncode=0, stdout="Status: active\nDefault: deny (incoming)\n")

        configure_cloudflare_firewall(_make_config(":8080"))

        mock_run.assert_has_calls(
            [
                call(
                    "systemctl is-active --quiet cloudflared",
                    check=False,
                    capture_output=True,
                ),
                call(["ufw", "status", "verbose"], check=False, capture_output=True),
                call(["ufw", "status", "numbered"], check=False, capture_output=True),
                call("ufw allow 8080/tcp comment 'antistatic direct port'"),
                call("ufw allow 3478/udp comment 'antistatic STUN'"),
            ]
        )

    @patch("web.cloudflare_steps.run")
    def test_inactive_tunnel_refuses_firewall_changes(self, mock_run):
        mock_run.return_value = SimpleNamespace(returncode=3)

        with self.assertRaisesRegex(RuntimeError, "before cloudflared is active"):
            configure_cloudflare_firewall(_make_config())

        mock_run.assert_called_once_with(
            "systemctl is-active --quiet cloudflared",
            check=False,
            capture_output=True,
        )

    def test_hostless_antistatic_cannot_publish_a_cloudflare_origin_port(self):
        from game.antistatic_steps import setup_antistatic_db, setup_antistatic_server

        config = _make_config(":443")
        config.antistatic_db = ":80"
        with patch("web.web_steps.install_nginx") as install:
            for setup in (setup_antistatic_server, setup_antistatic_db):
                with self.subTest(setup=setup.__name__):
                    with self.assertRaisesRegex(ValueError, "reserved by Cloudflare"):
                        setup(config)
            install.assert_not_called()


class TestConfigureNginxForCloudflare(unittest.TestCase):
    @patch("web.cloudflare_steps.run")
    def test_validates_and_reloads_generated_config(self, mock_run):
        mock_run.return_value = SimpleNamespace(returncode=0, stdout="", stderr="")
        with TemporaryDirectory() as tmp:
            conf_path = os.path.join(tmp, "cloudflare.conf")
            with patch("web.cloudflare_steps.NGINX_CLOUDFLARE_CONF", conf_path), \
                    patch("web.cloudflare_steps.NGINX_CLOUDFLARE_CONF_DIR", tmp):
                configure_nginx_for_cloudflare(_make_config())

            with open(conf_path, encoding="utf-8") as generated:
                content = generated.read()
                self.assertIn("set_real_ip_from 127.0.0.1;", content)
                self.assertIn("set_real_ip_from ::1;", content)
                self.assertIn("real_ip_header CF-Connecting-IP;", content)
        mock_run.assert_has_calls([
            call("nginx -t", check=False, capture_output=True),
            call("systemctl reload nginx", check=False, capture_output=True),
        ])

    @patch("web.cloudflare_steps.run")
    def test_unchanged_config_skips_validation_and_reload(self, mock_run):
        mock_run.return_value = SimpleNamespace(returncode=0, stdout="", stderr="")
        with TemporaryDirectory() as tmp:
            conf_path = os.path.join(tmp, "cloudflare.conf")
            with patch("web.cloudflare_steps.NGINX_CLOUDFLARE_CONF", conf_path), \
                    patch("web.cloudflare_steps.NGINX_CLOUDFLARE_CONF_DIR", tmp):
                configure_nginx_for_cloudflare(_make_config())
                mock_run.reset_mock()
                configure_nginx_for_cloudflare(_make_config())
        mock_run.assert_not_called()

    @patch("web.cloudflare_steps.run")
    def test_restores_previous_config_when_validation_fails(self, mock_run):
        mock_run.return_value = SimpleNamespace(
            returncode=1, stdout="", stderr="invalid config"
        )
        with TemporaryDirectory() as tmp:
            conf_path = os.path.join(tmp, "cloudflare.conf")
            with open(conf_path, "w", encoding="utf-8") as existing:
                existing.write("old config\n")
            with patch("web.cloudflare_steps.NGINX_CLOUDFLARE_CONF", conf_path), \
                    patch("web.cloudflare_steps.NGINX_CLOUDFLARE_CONF_DIR", tmp):
                with self.assertRaisesRegex(RuntimeError, "rejected"):
                    configure_nginx_for_cloudflare(_make_config())
            with open(conf_path, encoding="utf-8") as restored:
                self.assertEqual(restored.read(), "old config\n")


class TestRunCloudflareTunnelSetup(unittest.TestCase):
    @patch.dict(os.environ, {"BASALTWATER_SETUP_PROMPT_RELAY": "1"})
    @patch("web.cloudflare_steps.os.path.exists")
    @patch("web.cloudflare_steps.run")
    def test_initial_setup_starts_wizard_with_saved_friendly_name(self, run, exists):
        exists.side_effect = lambda path: not path.endswith("tunnel-state.json")
        run.return_value = SimpleNamespace(returncode=0)
        config = _make_config()
        config.friendly_name = "example_droplet"
        self.assertTrue(run_cloudflare_tunnel_setup(config, allow_create=True))
        command = run.call_args.args[0]
        self.assertEqual(command[-5:], [
            "--tunnel-name", "example_droplet", "--no-allow-direct", "--clear-access-sources",
            "--clear-managed-hostnames",
        ])
        self.assertEqual(run.call_args.kwargs, {"check": False, "interactive": True, "timeout": None})

    @patch.dict(os.environ, {"BASALTWATER_SETUP_PROMPT_RELAY": "0"})
    @patch("web.cloudflare_steps.sys.stdin.isatty", return_value=False)
    @patch("web.cloudflare_steps.os.path.exists")
    @patch("web.cloudflare_steps.run")
    def test_unattended_initial_creation_fails_without_firewall_changes(self, run, exists, _tty):
        exists.side_effect = lambda path: not path.endswith("tunnel-state.json")
        with self.assertRaisesRegex(RuntimeError, "interactive terminal"):
            run_cloudflare_tunnel_setup(_make_config(), allow_create=True)
        run.assert_not_called()

    @patch.dict(os.environ, {"BASALTWATER_SETUP_PROMPT_RELAY": "1"})
    @patch("web.cloudflare_steps.os.path.exists")
    @patch("web.cloudflare_steps.run")
    def test_cancelled_creation_is_not_reported_as_success(self, run, exists):
        exists.side_effect = lambda path: not path.endswith("tunnel-state.json")
        run.return_value = SimpleNamespace(returncode=1)
        with self.assertRaisesRegex(RuntimeError, "did not complete"):
            run_cloudflare_tunnel_setup(_make_config(), allow_create=True)
        run.assert_called_once()

    def test_helper_replaces_a_retired_runtime_link(self):
        with TemporaryDirectory() as tmp:
            source = os.path.join(tmp, "current.py")
            helper = os.path.join(tmp, "helper")
            with open(source, "w", encoding="utf-8") as script:
                script.write("# current runtime\n")
            os.symlink("/opt/infra_tools/retired.py", helper)
            with patch.object(cloudflare_steps, "CLOUDFLARE_SETUP_SOURCE", source), \
                    patch.object(cloudflare_steps, "CLOUDFLARE_SETUP_HELPER", helper), \
                    patch.object(cloudflare_steps, "run") as run:
                install_cloudflared_service_helper(_make_config())
            run.assert_called_once_with(["ln", "-sfn", source, helper])

    def test_helper_preserves_an_unmanaged_file(self):
        with TemporaryDirectory() as tmp:
            helper = os.path.join(tmp, "helper")
            with open(helper, "w", encoding="utf-8") as script:
                script.write("# manual helper\n")
            with patch.object(cloudflare_steps, "CLOUDFLARE_SETUP_SOURCE", helper), \
                    patch.object(cloudflare_steps, "CLOUDFLARE_SETUP_HELPER", helper), \
                    patch.object(cloudflare_steps, "run") as run:
                with self.assertRaisesRegex(RuntimeError, "unmanaged"):
                    install_cloudflared_service_helper(_make_config())
            run.assert_not_called()

    @patch("web.cloudflare_steps.os.path.exists")
    @patch("web.cloudflare_steps.run")
    def test_refresh_with_missing_state_does_not_create_a_tunnel(self, mock_run, mock_exists):
        mock_exists.side_effect = lambda path: not path.endswith("tunnel-state.json")

        self.assertFalse(run_cloudflare_tunnel_setup(_make_config()))

        mock_run.assert_not_called()

    @patch("web.cloudflare_steps.os.path.exists", return_value=True)
    @patch("web.cloudflare_steps.run")
    def test_failed_refresh_is_fatal(self, mock_run, _mock_exists):
        mock_run.return_value = SimpleNamespace(
            returncode=1,
            stdout="",
            stderr="service inactive",
        )

        with self.assertRaisesRegex(RuntimeError, "service inactive"):
            run_cloudflare_tunnel_setup(_make_config())

    @patch("web.cloudflare_steps.os.path.exists", return_value=True)
    @patch("web.cloudflare_steps.run")
    def test_setup_passes_only_the_selected_service_and_deployment_hostnames(self, run, _exists):
        run.return_value = SimpleNamespace(returncode=0)
        config = _make_config("lobby.example.com:8080")
        config.antistatic_db = ":8081"
        config.gogs = ["git.example.com:3000"]
        config.enable_webhook_builds = True
        config.webhook_domain = "intake.example.com"
        self.assertTrue(run_cloudflare_tunnel_setup(
            config, allow_create=True, deployed_hostnames=["site.example.com", "api.example.com"],
        ))
        argv = run.call_args.args[0]
        self.assertEqual(
            [argv[index + 1] for index, argument in enumerate(argv) if argument == "--managed-hostname"],
            ["api.example.com", "git.example.com", "intake.example.com", "lobby.example.com", "site.example.com"],
        )
        self.assertNotIn("--preserve-managed-hostnames", argv)

    @patch("web.cloudflare_steps.os.path.exists", return_value=True)
    @patch("web.cloudflare_steps.configure_cloudflare_firewall")
    @patch("web.cloudflare_steps.run", return_value=SimpleNamespace(returncode=0))
    def test_artifact_profile_passes_preserve_flag_to_tunnel_helper(self, run, firewall, _exists):
        config = _make_config()
        config.artifact_deployments = True
        config.cloudflare_allow_direct = True
        config.gogs = ["git.example.com:3000"]
        config.deploy_specs = [["new.example.com", "https://example.com/source.git"]]
        steps = dict(build_post_setup_steps(config, lambda *_: ("", "")))

        steps["Verifying Cloudflare tunnel activation"](config)

        self.assertEqual(run.call_args.args[0][3:], [
            "--non-interactive", "--allow-direct", "--clear-access-sources",
            "--preserve-managed-hostnames", "--managed-hostname", "git.example.com",
        ])
        firewall.assert_called_once_with(config)

    @patch("web.cloudflare_steps.os.path.exists", return_value=True)
    @patch("web.cloudflare_steps.configure_cloudflare_firewall")
    @patch("web.cloudflare_steps.run", return_value=SimpleNamespace(returncode=0))
    @patch("common.build_target_refresh.expected_artifact_hostnames",
           return_value=("beta.example.com", "192.0.2.3", "local"))
    def test_artifact_profile_publishes_verified_release_hostnames(self, hostnames, run, firewall, _exists):
        config = _make_config()
        config.artifact_deployments = True
        config.gogs = ["git.example.com:3000"]
        config.deploy_specs = [["unverified.example.com", "https://example.com/source.git"]]
        steps = dict(build_post_setup_steps(config, lambda *_: ("", "")))
        activation = "Verifying Cloudflare tunnel activation"
        self.assertLess(list(steps).index("Reconciling retained target artifacts"), list(steps).index(activation))

        steps[activation](config)

        hostnames.assert_called_once_with(config)
        self.assertEqual(run.call_args.args[0][3:], [
            "--non-interactive", "--no-allow-direct", "--clear-access-sources",
            "--preserve-managed-hostnames", "--managed-hostname", "beta.example.com",
            "--managed-hostname", "git.example.com",
        ])
        firewall.assert_called_once_with(config)

    def test_artifact_update_retains_approved_http_origins_and_skips_unselected_sites(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            credentials = root / "credentials.json"
            credentials.write_text("{}", encoding="utf-8")
            nginx = root / "sites-enabled"
            nginx.mkdir()
            (nginx / "example.conf").write_text(
                "server {\n"
                "  listen 127.0.0.1; server_name 'site.example.com' alias.example.com;\n"
                '  location / { return 200 "}"; }\n'
                "  location /name { return 200 ${host}; }\n"
                "}\n"
                "server { listen 80; server_name manual.example.com git.example.com unselected.example.com; }\n"
                "server { listen 443 ssl; server_name retired.example.com; }\n",
                encoding="utf-8",
            )
            (nginx / ".old.conf").write_text(
                "server { listen 80; server_name beta.example.com retired.example.com; }\n",
                encoding="utf-8",
            )
            tunnel = {"name": "example", "id": "tunnel-id", "credentials_file": str(credentials)}
            managed = ["site.example.com", "alias.example.com", "retired.example.com"]
            manual = ["manual.example.com"]
            sites = [{"hostname": name, "service": tunnel_setup.ORIGIN_SERVICE} for name in managed + manual]
            config_file = root / "config.yml"
            config_file.write_text(tunnel_setup.generate_config_yml(tunnel, sites), encoding="utf-8")
            state_file = root / "tunnel-state.json"
            with patch.object(tunnel_setup, "CONFIG_DIR", tmp), \
                    patch.object(tunnel_setup, "STATE_FILE", state_file), \
                    patch.object(tunnel_setup, "NGINX_SITES_DIR", nginx), \
                    patch.object(tunnel_setup, "check_root"), \
                    patch.object(tunnel_setup, "install_cloudflared") as install, \
                    patch.object(tunnel_setup, "_configure_firewall") as firewall, \
                    patch.object(tunnel_setup, "run_command", return_value=SimpleNamespace(returncode=0)), \
                    patch.object(tunnel_setup, "install_and_start_service", return_value=True) as service:
                tunnel_setup.save_state(tunnel, sites)
                with self.assertRaisesRegex(ValueError, "Review the legacy tunnel routes"):
                    tunnel_setup.main(interactive=False, preserve_managed_hostnames=True,
                                      managed_hostnames=["git.example.com"])
                service.assert_not_called()
                tunnel_setup.save_state(tunnel, sites, managed_hostnames=managed, hostnames=manual)
                original_state = state_file.read_bytes()
                original_config = config_file.read_bytes()
                with self.assertRaisesRegex(ValueError, r"No enabled Nginx HTTP origin for: beta\.example\.com"):
                    tunnel_setup.main(interactive=False, preserve_managed_hostnames=True,
                                      managed_hostnames=["beta.example.com"])
                with patch.object(tunnel_setup, "NGINX_SITES_DIR", root / "missing-sites"):
                    with self.assertRaisesRegex(ValueError, "Could not inspect enabled Nginx sites"):
                        tunnel_setup.main(interactive=False)
                self.assertEqual(state_file.read_bytes(), original_state)
                self.assertEqual(config_file.read_bytes(), original_config)
                install.assert_not_called()
                service.assert_not_called()
                firewall.assert_not_called()

                (nginx / "beta.conf").write_text(
                    "server { listen 80; server_name beta.example.com; }\n", encoding="utf-8",
                )
                for _ in range(2):
                    self.assertTrue(tunnel_setup.main(
                        interactive=False, preserve_managed_hostnames=True,
                        managed_hostnames=["beta.example.com", "git.example.com"],
                    ))
                saved = tunnel_setup.load_state()
                self.assertEqual(saved["managed_hostnames"], [
                    "alias.example.com", "beta.example.com", "git.example.com", "site.example.com",
                ])
                self.assertEqual(saved["hostnames"], manual)
                self.assertEqual([site["hostname"] for site in saved["sites"]], [
                    "alias.example.com", "beta.example.com", "git.example.com", "manual.example.com", "site.example.com",
                ])
                self.assertIn('hostname: "beta.example.com"', config_file.read_text(encoding="utf-8"))
                self.assertEqual(service.call_args_list, [
                    call(restart=True, post_quantum=False), call(restart=False, post_quantum=False),
                ])


if __name__ == "__main__":
    unittest.main()

"""Tests for the Cloudflare Tunnel provisioning helper."""

from __future__ import annotations

import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest.mock import call, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from web.service_tools import setup_cloudflare_tunnel as tunnel_setup
from web import cloudflared_runtime


class TestCloudflareTunnelState(unittest.TestCase):
    def test_installed_symlink_resolves_runtime_imports(self):
        with tempfile.TemporaryDirectory() as tmp:
            helper = os.path.join(tmp, "setup-cloudflare-tunnel")
            os.symlink(tunnel_setup.__file__, helper)
            result = subprocess.run(
                [sys.executable, "-I", helper, "--help"],
                cwd=tmp, capture_output=True, text=True, timeout=10,
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Cloudflare Tunnel Setup", result.stdout)
        self.assertIn("--post-quantum | --no-post-quantum", result.stdout)

    def test_missing_state_returns_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(tunnel_setup, "STATE_FILE", os.path.join(tmp, "missing.json")):
                self.assertIsNone(tunnel_setup.load_state())

    def test_malformed_state_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_path = os.path.join(tmp, "tunnel-state.json")
            with open(state_path, "w", encoding="utf-8") as state_file:
                state_file.write("not-json")
            with patch.object(tunnel_setup, "STATE_FILE", state_path):
                with self.assertRaisesRegex(ValueError, "Could not load"):
                    tunnel_setup.load_state()

    def test_saved_direct_policy_rejects_malformed_values(self):
        state = {
            'tunnel': {'name': 'example', 'id': 'id', 'credentials_file': '/etc/cloudflared/id.json'},
            'sites': [],
        }
        with tempfile.TemporaryDirectory() as tmp:
            state_path = os.path.join(tmp, 'state.json')
            for field, value in (('allow_direct', 'false'), ('allow_direct', 1), ('access_sources', None), ('access_sources', ['example.com'])):
                with self.subTest(field=field, value=value):
                    with open(state_path, 'w', encoding='utf-8') as handle:
                        json.dump({**state, field: value}, handle)
                    with patch.object(tunnel_setup, 'STATE_FILE', state_path):
                        with self.assertRaises(ValueError):
                            tunnel_setup.load_state()

    def test_generated_yaml_quotes_values_and_validates_hosts(self):
        content = tunnel_setup.generate_config_yml(
            {
                "name": "basaltwater",
                "id": "tunnel-id",
                "credentials_file": "/etc/cloudflared/tunnel.json",
            },
            [{"hostname": "example.com", "service": "http://localhost:80"}],
        )
        self.assertIn('tunnel: "tunnel-id"', content)
        self.assertIn('credentials-file: "/etc/cloudflared/tunnel.json"', content)
        self.assertIn('hostname: "example.com"', content)
        self.assertIn('httpHostHeader: "example.com"', content)

        with self.assertRaisesRegex(ValueError, "Invalid tunnel hostname"):
            tunnel_setup.generate_config_yml(
                {
                    "id": "tunnel-id",
                    "credentials_file": "/etc/cloudflared/tunnel.json",
                },
                [{"hostname": "bad;hostname", "service": "http://localhost:80"}],
            )

    def test_state_validation_rejects_invalid_shapes(self):
        cases = (
            ([], "JSON object"),
            ({"tunnel": {}, "sites": []}, "invalid name"),
            (
                {
                    "tunnel": {
                        "name": "basaltwater",
                        "id": "tunnel-id",
                        "credentials_file": "relative.json",
                    },
                    "sites": [],
                },
                "credentials path must be absolute",
            ),
            (
                {
                    "tunnel": {
                        "name": "basaltwater",
                        "id": "tunnel-id",
                        "credentials_file": "/etc/cloudflared/tunnel.json",
                    },
                    "sites": "not-a-list",
                },
                "missing its sites list",
            ),
            ({"post_quantum": "false"}, "invalid post_quantum flag"),
            (
                {
                    "tunnel": {
                        "name": "basaltwater",
                        "id": "tunnel-id",
                        "credentials_file": "/etc/cloudflared/tunnel.json",
                    },
                    "sites": [{"hostname": "example.com", "service": "https://origin"}],
                },
                "unsupported origin",
            ),
        )
        with tempfile.TemporaryDirectory() as tmp:
            state_path = os.path.join(tmp, "tunnel-state.json")
            for state, message in cases:
                with self.subTest(message=message):
                    with open(state_path, "w", encoding="utf-8") as state_file:
                        json.dump(state, state_file)
                    with patch.object(tunnel_setup, "STATE_FILE", state_path):
                        with self.assertRaisesRegex(ValueError, message):
                            tunnel_setup.load_state()

    def test_discovery_deduplicates_and_skips_invalid_hosts(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "site.conf"), "w", encoding="utf-8") as config:
                config.write(
                    "server { server_name example.com Example.com. invalid_host _; }\n"
                )
            with patch.object(tunnel_setup, "NGINX_SITES_DIR", tmp):
                names = tunnel_setup.enabled_nginx_hostnames()
        self.assertEqual(names, {"example.com"})

    def test_discovery_reads_quoted_names_without_publishing_comments_or_log_strings(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "site.conf"), "w", encoding="utf-8") as config:
                config.write(
                    '# server_name retired.example.com;\n'
                    'log_format sample "server_name log.example.com;";\n'
                    'server { listen 80; server_name "app.example.com" # old.example.com;\n'
                    "  'api.example.com'; }\n"
                )
            with patch.object(tunnel_setup, "NGINX_SITES_DIR", tmp):
                names = tunnel_setup.enabled_nginx_hostnames()
        self.assertEqual(names, {"app.example.com", "api.example.com"})

    def test_discovery_does_not_create_public_ingress_for_local_ip_server_names(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "site.conf"), "w", encoding="utf-8") as config:
                config.write(
                    "server { server_name localhost 127.0.0.1 192.168.0.52 ::1 app.example.com; }\n"
                    "server { listen 443 ssl; server_name admin.example.com; }\n"
                )
            with patch.object(tunnel_setup, "NGINX_SITES_DIR", tmp):
                names = tunnel_setup.enabled_nginx_hostnames()
        self.assertEqual(names, {"app.example.com"})

    def test_generate_config_rejects_unsupported_origin(self):
        with self.assertRaisesRegex(ValueError, "Unsupported tunnel origin"):
            tunnel_setup.generate_config_yml(
                {"id": "tunnel-id", "credentials_file": "/etc/cloudflared/tunnel.json"},
                [{"hostname": "example.com", "service": "https://origin"}],
            )


class TestCloudflareTunnelRefresh(unittest.TestCase):
    def setUp(self):
        self.refresh_package = self.enterContext(
            patch.object(tunnel_setup, "refresh_cloudflared_service", return_value=False)
        )

    def test_failed_initial_activation_preserves_direct_policy_for_resume(self):
        with tempfile.TemporaryDirectory() as tmp:
            credentials = os.path.join(tmp, 'tunnel.json')
            with open(credentials, 'w', encoding='utf-8') as handle:
                handle.write('{}')
            tunnel = {'name': 'example', 'id': 'id', 'credentials_file': credentials}
            with patch.object(tunnel_setup, 'CONFIG_DIR', tmp), \
                    patch.object(tunnel_setup, 'STATE_FILE', os.path.join(tmp, 'state.json')), \
                    patch.object(tunnel_setup, 'check_root'), \
                    patch.object(tunnel_setup, 'install_cloudflared'), \
                    patch.object(tunnel_setup, 'authenticate_cloudflare'), \
                    patch.object(tunnel_setup, 'create_tunnel', return_value=tunnel) as create, \
                    patch.object(tunnel_setup, 'enabled_nginx_hostnames', return_value={'example.com'}), \
                    patch.object(tunnel_setup, '_write_config_file'), \
                    patch.object(tunnel_setup, 'setup_input', side_effect=['', 'y']), \
                    patch.object(tunnel_setup, 'install_and_start_service', side_effect=[False, True]), \
                    patch.object(tunnel_setup, '_configure_firewall') as firewall:
                with self.assertRaisesRegex(RuntimeError, 'did not become active'):
                    tunnel_setup.main(tunnel_name='example', allow_direct=True, hostnames=['example.com'])
                saved = tunnel_setup.load_state()
                self.assertTrue(saved['allow_direct'])
                self.assertTrue(saved['pending_activation'])
                firewall.assert_not_called()
                self.assertTrue(tunnel_setup.main(interactive=False))
                self.assertTrue(tunnel_setup.load_state()['allow_direct'])
                self.assertNotIn('pending_activation', tunnel_setup.load_state())
                firewall.assert_called_once_with(allow_direct=True, access_sources=[])
                create.assert_called_once()

    def test_unchanged_tunnel_preserves_sources_and_can_clear_direct_access(self):
        with tempfile.TemporaryDirectory() as tmp:
            credentials = os.path.join(tmp, 'tunnel.json')
            with open(credentials, 'w', encoding='utf-8') as handle:
                handle.write('{}')
            tunnel = {'name': 'example', 'id': 'id', 'credentials_file': credentials}
            sites = [{'hostname': 'example.com', 'service': 'http://localhost:80'}]
            with patch.object(tunnel_setup, 'CONFIG_DIR', tmp), \
                    patch.object(tunnel_setup, 'STATE_FILE', os.path.join(tmp, 'state.json')), \
                    patch.object(tunnel_setup, 'check_root'), \
                    patch.object(tunnel_setup, 'install_cloudflared'), \
                    patch.object(tunnel_setup, 'enabled_nginx_hostnames', return_value={'example.com'}), \
                    patch.object(tunnel_setup, '_config_is_current', return_value=True), \
                    patch.object(tunnel_setup, '_write_config_file') as write_config, \
                    patch.object(tunnel_setup, 'install_and_start_service', return_value=True) as service, \
                    patch.object(tunnel_setup, '_configure_firewall') as firewall:
                tunnel_setup.save_state(
                    tunnel, sites, allow_direct=True, access_sources=['192.168.0.52/24'],
                    managed_hostnames=['example.com'],
                )
                self.assertTrue(tunnel_setup.main(interactive=False))
                firewall.assert_called_with(allow_direct=True, access_sources=['192.168.0.0/24'])
                self.assertTrue(tunnel_setup.main(interactive=False, allow_direct=False, access_sources=[]))
                firewall.assert_called_with(allow_direct=False, access_sources=[])
                self.assertFalse(tunnel_setup.load_state()['allow_direct'])
                self.assertEqual(tunnel_setup.load_state()['access_sources'], [])
                write_config.assert_not_called()
                self.assertEqual(service.call_args_list, [
                    call(restart=False, post_quantum=False), call(restart=False, post_quantum=False),
                ])

    def test_initial_creation_uses_suggested_name_and_applies_policy_after_activation(self):
        tunnel = {"name": "example_droplet", "id": "id", "credentials_file": "/etc/cloudflared/id.json"}
        with patch.object(tunnel_setup, "check_root"), patch.object(
            tunnel_setup, "load_state", return_value=None
        ), patch.object(tunnel_setup, "install_cloudflared"), patch.object(
            tunnel_setup, "authenticate_cloudflare"
        ), patch.object(tunnel_setup, "setup_input", side_effect=["", "y"]), patch.object(
            tunnel_setup, "create_tunnel", return_value=tunnel
        ) as create, patch.object(tunnel_setup, "save_state"), patch.object(
            tunnel_setup, "enabled_nginx_hostnames", return_value={"example.com"}
        ), patch.object(tunnel_setup, "_write_config_file"), patch.object(
            tunnel_setup, "install_and_start_service", side_effect=[False, True]
        ), patch.object(
            tunnel_setup, "_configure_firewall"
        ) as close:
            with self.assertRaisesRegex(RuntimeError, "did not become active"):
                tunnel_setup.main(tunnel_name="example_droplet", managed_hostnames=["example.com"])
            close.assert_not_called()
            with patch.object(tunnel_setup, "setup_input", side_effect=["", "y"]):
                self.assertTrue(tunnel_setup.main(tunnel_name="example_droplet", managed_hostnames=["example.com"]))
            create.assert_called_with("example_droplet")
            close.assert_called_once()

    def test_write_config_validation_failure_preserves_existing_file_and_cleans_temp(self):
        with tempfile.TemporaryDirectory() as tmp:
            config_path = os.path.join(tmp, "config.yml")
            with open(config_path, "w", encoding="utf-8") as config_file:
                config_file.write("old config\n")
            with patch.object(
                tunnel_setup,
                "run_command",
                return_value=SimpleNamespace(
                    returncode=1, stdout="", stderr="invalid ingress"
                ),
            ) as run_command:
                with self.assertRaisesRegex(ValueError, "invalid ingress"):
                    tunnel_setup._write_config_file(config_path, "new config\n")

            with open(config_path, encoding="utf-8") as config_file:
                self.assertEqual(config_file.read(), "old config\n")
            temporary_files = [
                name for name in os.listdir(tmp) if name.startswith(".cloudflared-config-")
            ]
            self.assertEqual(temporary_files, [])
            self.assertEqual(run_command.call_count, 1)
            command = run_command.call_args.args[0]
            self.assertEqual(command[:3], ["cloudflared", "tunnel", "--config"])
            self.assertNotEqual(command[3], config_path)
            self.assertEqual(command[4:], ["ingress", "validate"])

    def test_write_config_success_replaces_file_with_private_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            config_path = os.path.join(tmp, "config.yml")
            with patch.object(
                tunnel_setup,
                "run_command",
                return_value=SimpleNamespace(returncode=0, stdout="", stderr=""),
            ):
                tunnel_setup._write_config_file(config_path, "new config\n")

            with open(config_path, encoding="utf-8") as config_file:
                self.assertEqual(config_file.read(), "new config\n")
            self.assertEqual(stat.S_IMODE(os.stat(config_path).st_mode), 0o600)

    def test_existing_config_validation_distinguishes_missing_invalid_and_valid(self):
        with tempfile.TemporaryDirectory() as tmp:
            config_path = os.path.join(tmp, "config.yml")
            with patch.object(tunnel_setup, "run_command") as run_command:
                self.assertFalse(tunnel_setup._config_is_current(config_path, "config\n"))
                run_command.assert_not_called()

            with open(config_path, "w", encoding="utf-8") as config_file:
                config_file.write("config\n")
            with patch.object(tunnel_setup, "run_command") as run_command:
                self.assertFalse(tunnel_setup._config_is_current(config_path, "different\n"))
                run_command.assert_not_called()
            for returncode, expected in ((1, False), (0, True)):
                with self.subTest(returncode=returncode):
                    with patch.object(
                        tunnel_setup,
                        "run_command",
                        return_value=SimpleNamespace(
                            returncode=returncode,
                            stdout="",
                            stderr="invalid" if returncode else "",
                        ),
                    ) as run_command:
                        self.assertEqual(tunnel_setup._config_is_current(config_path, "config\n"), expected)
                    run_command.assert_called_once()
                    self.assertEqual(
                        run_command.call_args.args[0],
                        ["cloudflared", "tunnel", "--config", config_path, "ingress", "validate"],
                    )

    def test_ensure_service_running_accepts_active_service_without_starting(self):
        with patch.object(
            tunnel_setup,
            "run_command",
            return_value=SimpleNamespace(returncode=0, stdout="active", stderr=""),
        ) as run_command:
            self.assertTrue(tunnel_setup._ensure_service_running())

        run_command.assert_called_once_with(
            ["systemctl", "is-active", "cloudflared"],
            check=False,
            capture_output=True,
            timeout=30,
        )

    def test_ensure_service_running_reports_start_and_activation_failures(self):
        cases = (
            (
                [
                    SimpleNamespace(returncode=3, stdout="", stderr="inactive"),
                    SimpleNamespace(returncode=1, stdout="", stderr="denied"),
                ],
                False,
            ),
            (
                [
                    SimpleNamespace(returncode=3, stdout="", stderr="inactive"),
                    SimpleNamespace(returncode=0, stdout="", stderr=""),
                    SimpleNamespace(returncode=3, stdout="", stderr="still inactive"),
                ],
                False,
            ),
            (
                [
                    SimpleNamespace(returncode=3, stdout="", stderr="inactive"),
                    SimpleNamespace(returncode=0, stdout="", stderr=""),
                    SimpleNamespace(returncode=0, stdout="active", stderr=""),
                ],
                True,
            ),
        )
        for results, expected in cases:
            with self.subTest(expected=expected, calls=len(results)):
                with patch.object(tunnel_setup, "run_command", side_effect=results) as run_command, \
                        patch.object(tunnel_setup, "_show_service_diagnostics") as diagnostics:
                    self.assertEqual(tunnel_setup._ensure_service_running(), expected)
                self.assertEqual(run_command.call_count, len(results))
                self.assertEqual(diagnostics.call_count, 0 if expected else 1)

    def test_standalone_helper_leaves_an_inactive_firewall_and_ssh_policy_untouched(self):
        with patch.object(tunnel_setup, "run_command", return_value=SimpleNamespace(
            returncode=0, stdout="Status: inactive\n",
        )) as run_command, patch.object(tunnel_setup, "can_manage_firewall", return_value=True):
            with self.assertRaisesRegex(RuntimeError, "configure the firewall"):
                tunnel_setup._configure_firewall(allow_direct=False, access_sources=[])
        run_command.assert_called_once_with(["ufw", "status", "verbose"], check=False, capture_output=True)

    def test_restart_failure_is_not_reported_as_a_successful_refresh(self):
        with patch.object(tunnel_setup, "run_command", return_value=SimpleNamespace(
            returncode=1, stdout="", stderr="restart failed",
        )) as run_command, patch.object(tunnel_setup, "_show_service_diagnostics") as diagnostics:
            self.assertFalse(tunnel_setup._ensure_service_running(restart=True))
        run_command.assert_called_once_with(
            ["systemctl", "restart", "cloudflared"], check=False, capture_output=True,
            timeout=tunnel_setup.SERVICE_COMMAND_TIMEOUT,
        )
        diagnostics.assert_called_once()

    def test_existing_service_is_restarted_without_reinstallation(self):
        with tempfile.TemporaryDirectory() as tmp:
            drop_in = os.path.join(tmp, "cloudflared.service.d", "50-basaltwater-startup.conf")
            with patch.object(tunnel_setup, "SERVICE_STARTUP_DROP_IN", drop_in), \
                    patch.object(tunnel_setup, "run_command", return_value=SimpleNamespace(
                        returncode=0, stdout="loaded\n", stderr="",
                    )) as run_command:
                self.assertTrue(tunnel_setup.install_and_start_service(restart=True))
            with open(drop_in, encoding="utf-8") as config:
                self.assertIn("TimeoutStartSec=120s", config.read())
            self.assertEqual(stat.S_IMODE(os.stat(drop_in).st_mode), 0o644)
        self.assertEqual([item.args[0] for item in run_command.call_args_list], [
            ["systemctl", "daemon-reload"],
            ["systemctl", "show", "cloudflared", "--property=LoadState", "--value"],
            ["systemctl", "enable", "cloudflared"],
            ["systemctl", "restart", "cloudflared"],
            ["systemctl", "is-active", "cloudflared"],
        ])

    def test_package_activation_without_ingress_changes_reports_success_or_failure(self):
        for fails in (False, True):
            with self.subTest(fails=fails), tempfile.TemporaryDirectory() as tmp:
                self.refresh_package.reset_mock()
                self.refresh_package.return_value = True
                self.refresh_package.side_effect = RuntimeError("old executable still running") if fails else None
                with patch.object(tunnel_setup, "SERVICE_STARTUP_DROP_IN", os.path.join(tmp, "startup.conf")), \
                        patch.object(tunnel_setup, "run_command", return_value=SimpleNamespace(
                            returncode=0, stdout="loaded\n", stderr="",
                        )), patch.object(tunnel_setup, "_show_service_diagnostics") as diagnostics:
                    self.assertEqual(tunnel_setup.install_and_start_service(), not fails)
                self.refresh_package.assert_called_once()
                self.assertEqual(diagnostics.call_count, int(fails))

    def test_strict_service_checks_loaded_and_running_transport_settings(self):
        managed_command = ["/usr/bin/cloudflared", "--no-autoupdate",
                           "--config", "/etc/cloudflared/config.yml", "tunnel", "run"]
        overridden_command = [*managed_command, "--protocol", "http2"]
        unset_environment = "TUNNEL_POST_QUANTUM TUNNEL_TOKEN TUNNEL_TOKEN_FILE TUNNEL_TRANSPORT_PROTOCOL"
        for argv, service_type, unset, live_argv, live_env, can_start, accepted in (
            (managed_command, "notify", unset_environment, managed_command, b"LANG=C\0", True, True),
            (managed_command, "notify", unset_environment, managed_command,
             b"TUNNEL_TRANSPORT_PROTOCOL=http2\0", True, False),
            (managed_command, "notify", unset_environment, overridden_command, b"", True, False),
            (overridden_command, "notify", unset_environment, managed_command, b"", False, False),
            (managed_command, "notify", "TUNNEL_POST_QUANTUM", managed_command, b"", False, False),
            (managed_command, "simple", unset_environment, managed_command, b"", False, False),
        ):
            with (
                self.subTest(argv=argv, service_type=service_type, unset=unset, live_argv=live_argv, live_env=live_env),
                tempfile.TemporaryDirectory() as tmp,
            ):
                startup_path = os.path.join(tmp, "startup.conf")
                proc = os.path.join(tmp, "123")
                os.mkdir(proc)
                with open(os.path.join(proc, "cmdline"), "wb") as handle:
                    handle.write(b"\0".join(os.fsencode(argument) for argument in live_argv) + b"\0")
                with open(os.path.join(proc, "environ"), "wb") as handle:
                    handle.write(live_env)
                service = SimpleNamespace(returncode=0, stdout=(
                    f"Type={service_type}\nUnsetEnvironment={unset}\n"
                ), stderr="")
                command = SimpleNamespace(returncode=0, stdout=json.dumps({
                    "type": "a(sasbttttuii)",
                    "data": [[argv[0], argv, False, 0, 0, 0, 0, 0, 0, 0]],
                }), stderr="")
                loaded = SimpleNamespace(returncode=0, stdout="loaded\n", stderr="")
                responses = [loaded, loaded, service]
                if service_type == "notify" and unset == unset_environment:
                    responses.append(command)
                if can_start:
                    responses.extend([loaded, SimpleNamespace(returncode=0, stdout="123\n", stderr="")])
                with (
                    patch.object(tunnel_setup, "SERVICE_STARTUP_DROP_IN", startup_path),
                    patch.object(tunnel_setup, "PROC_ROOT", tmp),
                    patch.object(tunnel_setup, "_run_service_command", side_effect=responses) as run,
                    patch.object(tunnel_setup, "_ensure_service_running", return_value=True) as start,
                ):
                    self.assertEqual(tunnel_setup.install_and_start_service(restart=True, post_quantum=True), accepted)

                with open(startup_path, encoding="utf-8") as handle:
                    self.assertIn(f"UnsetEnvironment={unset_environment}\n", handle.read())
                if can_start:
                    start.assert_called_once_with(restart=True)
                else:
                    start.assert_not_called()
                    self.assertNotIn(call(["systemctl", "enable", "cloudflared"]), run.call_args_list)

    def test_new_service_keeps_initial_connection_and_has_grace_before_install(self):
        with tempfile.TemporaryDirectory() as tmp:
            drop_in = os.path.join(tmp, "cloudflared.service.d", "50-basaltwater-startup.conf")

            def command_result(command, **_kwargs):
                with open(drop_in, encoding="utf-8") as config:
                    self.assertIn("TimeoutStartSec=120s", config.read())
                stdout = "not-found\n" if "--property=LoadState" in command else "active\n"
                return SimpleNamespace(returncode=0, stdout=stdout, stderr="")

            with patch.object(tunnel_setup, "SERVICE_STARTUP_DROP_IN", drop_in), \
                    patch.object(tunnel_setup, "run_command", side_effect=command_result) as run_command:
                self.assertTrue(tunnel_setup.install_and_start_service(restart=True))
        commands = [item.args[0] for item in run_command.call_args_list]
        self.assertIn(
            ["cloudflared", "--config", "/etc/cloudflared/config.yml", "service", "install"],
            commands,
        )
        self.assertNotIn(["systemctl", "restart", "cloudflared"], commands)
        self.assertNotIn(["systemctl", "start", "cloudflared"], commands)

    def test_service_command_bounds_timeout_and_handles_missing_executable(self):
        command = ["systemctl", "restart", "cloudflared"]
        for error, expected in (
            (tunnel_setup.CommandTimeoutError("systemctl restart cloudflared", 240), 124),
            (FileNotFoundError("systemctl unavailable"), 127),
        ):
            with self.subTest(error=type(error).__name__), \
                    patch.object(tunnel_setup, "run_bounded_command", side_effect=error) as run_command:
                result = tunnel_setup._run_service_command(command, timeout=240)
                self.assertEqual(result.returncode, expected)
                self.assertTrue(result.stderr)
                run_command.assert_called_once_with(command, check=False, capture_output=True, timeout=240)

    def test_service_configuration_failures_do_not_start_or_reinstall(self):
        ok = SimpleNamespace(returncode=0, stdout="", stderr="")
        failure = SimpleNamespace(returncode=1, stdout="", stderr="systemd unavailable")
        loaded = SimpleNamespace(returncode=0, stdout="loaded", stderr="")
        masked = SimpleNamespace(returncode=0, stdout="masked", stderr="")
        for results in ([failure], [ok, failure], [ok, masked], [ok, loaded, failure]):
            with self.subTest(calls=len(results)), tempfile.TemporaryDirectory() as tmp:
                with patch.object(tunnel_setup, "SERVICE_STARTUP_DROP_IN", os.path.join(tmp, "startup.conf")), \
                        patch.object(tunnel_setup, "run_command", side_effect=results), \
                        patch.object(tunnel_setup, "_show_service_diagnostics") as diagnostics, \
                        patch.object(tunnel_setup, "_ensure_service_running") as ensure:
                    self.assertFalse(tunnel_setup.install_and_start_service(restart=True))
                diagnostics.assert_called_once()
                ensure.assert_not_called()

    def test_service_install_failure_reports_diagnostics_and_can_be_retried(self):
        with tempfile.TemporaryDirectory() as tmp:
            drop_in = os.path.join(tmp, "startup.conf")
            ok = SimpleNamespace(returncode=0, stdout="", stderr="")
            missing = SimpleNamespace(returncode=0, stdout="not-found\n", stderr="")
            loaded = SimpleNamespace(returncode=0, stdout="loaded\n", stderr="")
            timeout = subprocess.TimeoutExpired(["cloudflared", "service", "install"], 240)
            with patch.object(tunnel_setup, "SERVICE_STARTUP_DROP_IN", drop_in), \
                    patch.object(tunnel_setup, "run_command", side_effect=[ok, missing, timeout]) as run_command, \
                    patch.object(tunnel_setup, "_show_service_diagnostics") as diagnostics:
                self.assertFalse(tunnel_setup.install_and_start_service(restart=True))
                diagnostics.assert_called_once()
                run_command.assert_called_with(
                    ["cloudflared", "--config", "/etc/cloudflared/config.yml", "service", "install"],
                    check=False, capture_output=True, timeout=240,
                )
            # A timed-out installation may already have written the unit. A
            # retry reuses it and activates the still-pending configuration.
            with patch.object(tunnel_setup, "SERVICE_STARTUP_DROP_IN", drop_in), \
                    patch.object(tunnel_setup, "run_command", side_effect=[ok, loaded, ok, ok, ok]) as run_command:
                self.assertTrue(tunnel_setup.install_and_start_service(restart=True))
            commands = [item.args[0] for item in run_command.call_args_list]
            self.assertIn(["systemctl", "restart", "cloudflared"], commands)
            self.assertFalse(any(item[0] == "cloudflared" for item in commands))

    def test_diagnostics_show_connection_errors_and_redact_inline_secrets(self):
        journal = (
            "INF Settings: map[token:settings-secret]\n"
            'ERR token="inline-secret" TunnelSecret:json-secret\n'
            "ERR Authorization: Bearer bearer-secret\n"
            "ERR failed to dial QUIC: timeout\n"
        )
        results = [
            SimpleNamespace(returncode=0, stdout="cloudflared version 2026.5.2", stderr=""),
            SimpleNamespace(returncode=0, stdout="Result=timeout", stderr=""),
            SimpleNamespace(returncode=0, stdout=journal, stderr=""),
        ]
        output = io.StringIO()
        with patch.object(tunnel_setup, "run_command", side_effect=results) as run_command, redirect_stdout(output):
            tunnel_setup._show_service_diagnostics()
        self.assertIn("Result=timeout", output.getvalue())
        self.assertIn("failed to dial QUIC: timeout", output.getvalue())
        self.assertIn("7844", output.getvalue())
        for secret in ("settings-secret", "inline-secret", "json-secret", "bearer-secret"):
            self.assertNotIn(secret, output.getvalue())
        self.assertTrue(all(item.kwargs["timeout"] == 10 for item in run_command.call_args_list))

    def test_unattended_legacy_refresh_requires_explicit_selection(self):
        with patch.object(tunnel_setup, "check_root"), patch.object(
            tunnel_setup, "load_state", return_value={"tunnel": {}, "sites": []}
        ), patch.object(tunnel_setup, "install_cloudflared") as install_cloudflared:
            with self.assertRaisesRegex(ValueError, "Review the legacy tunnel routes"):
                tunnel_setup.main(interactive=False)

        install_cloudflared.assert_not_called()

    def test_non_interactive_refresh_skips_config_write_when_nothing_changed(self):
        state = {
            "tunnel": {
                "name": "basaltwater",
                "id": "tunnel-id",
                "credentials_file": "/etc/cloudflared/tunnel.json",
            },
            "sites": [{"hostname": "example.com", "service": "http://localhost:80"}],
            "managed_hostnames": ["example.com"],
            "hostnames": [],
            "allow_direct": False,
            "access_sources": [],
        }
        with patch.object(tunnel_setup, "check_root"), patch.object(
            tunnel_setup, "load_state", return_value=state
        ), patch.object(tunnel_setup, "install_cloudflared"), patch.object(
            tunnel_setup,
            "enabled_nginx_hostnames",
            return_value={"example.com", "new-unrelated.example.com"},
        ), patch.object(tunnel_setup, "_config_is_current", return_value=True), patch.object(
            tunnel_setup.os.path, "isfile", return_value=True
        ), patch.object(tunnel_setup, "_write_config_file") as write_config, patch.object(
            tunnel_setup, "save_state"
        ) as save_state, patch.object(
            tunnel_setup, "install_and_start_service", return_value=True
        ), patch.object(tunnel_setup, "_configure_firewall"):
            self.assertTrue(tunnel_setup.main(interactive=False))

        write_config.assert_not_called()
        save_state.assert_not_called()

    def test_failed_refresh_keeps_applied_policy_and_retries_selected_routes(self):
        with tempfile.TemporaryDirectory() as tmp:
            credentials = os.path.join(tmp, "tunnel.json")
            with open(credentials, "w", encoding="utf-8") as handle:
                handle.write("{}")
            tunnel = {"name": "example", "id": "id", "credentials_file": credentials}
            old_sites = [{"hostname": "old.example.com", "service": "http://localhost:80"}]
            with patch.object(tunnel_setup, "STATE_FILE", os.path.join(tmp, "state.json")), \
                    patch.object(tunnel_setup, "CONFIG_DIR", tmp), \
                    patch.object(tunnel_setup, "check_root"), \
                    patch.object(tunnel_setup, "install_cloudflared"), \
                    patch.object(tunnel_setup, "enabled_nginx_hostnames", return_value={"new.example.com"}), \
                    patch.object(tunnel_setup, "_write_config_file"), \
                    patch.object(tunnel_setup, "install_and_start_service", side_effect=[False, True]) as service, \
                    patch.object(tunnel_setup, "_configure_firewall") as firewall:
                tunnel_setup.save_state(tunnel, old_sites, hostnames=["old.example.com"])
                self.assertFalse(tunnel_setup.main(
                    interactive=False, hostnames=["new.example.com"], allow_direct=True,
                ))
                saved = tunnel_setup.load_state()
                self.assertEqual(saved["sites"], old_sites)
                self.assertTrue(saved["pending_activation"])
                self.assertFalse(saved["allow_direct"])
                firewall.assert_not_called()
                self.assertTrue(tunnel_setup.main(interactive=False))
                self.assertEqual(service.call_args_list, [
                    call(restart=True, post_quantum=False), call(restart=True, post_quantum=False),
                ])
                firewall.assert_called_once_with(allow_direct=False, access_sources=[])
                self.assertEqual(tunnel_setup.load_state()["sites"][0]["hostname"], "new.example.com")

    def test_failed_config_repair_retries_activation_even_with_unchanged_routes(self):
        with tempfile.TemporaryDirectory() as tmp:
            credentials = os.path.join(tmp, "tunnel.json")
            with open(credentials, "w", encoding="utf-8") as handle:
                handle.write("{}")
            state_path = os.path.join(tmp, "tunnel-state.json")
            tunnel = {"name": "basaltwater", "id": "tunnel-id", "credentials_file": credentials}
            sites = [{"hostname": "example.com", "service": "http://localhost:80"}]
            with patch.object(tunnel_setup, "STATE_FILE", state_path), \
                    patch.object(tunnel_setup, "CONFIG_DIR", tmp), \
                    patch.object(tunnel_setup, "check_root"), \
                    patch.object(tunnel_setup, "install_cloudflared"), \
                    patch.object(tunnel_setup, "enabled_nginx_hostnames", return_value={"example.com"}), \
                    patch.object(tunnel_setup, "_config_is_current", return_value=False), \
                    patch.object(tunnel_setup, "_write_config_file"), \
                    patch.object(tunnel_setup, "_configure_firewall"), \
                    patch.object(tunnel_setup, "install_and_start_service", side_effect=[False, True]) as ensure_service:
                tunnel_setup.save_state(tunnel, sites, hostnames=["example.com"])
                self.assertFalse(tunnel_setup.main(interactive=False))
                self.assertTrue(tunnel_setup.load_state()["pending_activation"])
                self.assertTrue(tunnel_setup.main(interactive=False))
                self.assertNotIn("pending_activation", tunnel_setup.load_state())
                self.assertEqual(ensure_service.call_args_list, [
                    call(restart=True, post_quantum=False), call(restart=True, post_quantum=False),
                ])

    def test_post_quantum_policy_survives_failed_activation_and_refresh(self):
        with tempfile.TemporaryDirectory() as tmp:
            credentials = os.path.join(tmp, "tunnel.json")
            with open(credentials, "w", encoding="utf-8") as handle:
                handle.write("{}")
            config_path = os.path.join(tmp, "config.yml")
            tunnel = {"name": "example", "id": "id", "credentials_file": credentials}
            sites = [{"hostname": "example.com", "service": "http://localhost:80"}]
            validated = SimpleNamespace(returncode=0, stdout="", stderr="")
            startup_path = os.path.join(tmp, "startup.conf")
            outcomes = iter([False, True, True, False, True, True, True])

            def activate(*, restart, post_quantum):
                content = (
                    tunnel_setup.STRICT_SERVICE_STARTUP_CONTENT if post_quantum
                    else tunnel_setup.SERVICE_STARTUP_CONTENT
                )
                with open(startup_path, "w", encoding="utf-8") as handle:
                    handle.write(content)
                return next(outcomes)

            with patch.object(tunnel_setup, "STATE_FILE", os.path.join(tmp, "state.json")), \
                    patch.object(tunnel_setup, "CONFIG_DIR", tmp), \
                    patch.object(tunnel_setup, "SERVICE_STARTUP_DROP_IN", startup_path), \
                    patch.object(tunnel_setup, "check_root"), \
                    patch.object(tunnel_setup, "install_cloudflared"), \
                    patch.object(tunnel_setup, "enabled_nginx_hostnames", return_value={"example.com"}), \
                    patch.object(tunnel_setup, "run_command", return_value=validated), \
                    patch.object(tunnel_setup, "install_and_start_service", side_effect=activate) as service, \
                    patch.object(tunnel_setup, "_configure_firewall") as firewall:
                tunnel_setup.save_state(tunnel, sites, hostnames=["example.com"])
                self.assertFalse(tunnel_setup.main(interactive=False, post_quantum=True))
                saved = tunnel_setup.load_state()
                self.assertTrue(saved["post_quantum"])
                self.assertTrue(saved["pending_activation"])
                firewall.assert_not_called()

                self.assertTrue(tunnel_setup.main(interactive=False))
                self.assertNotIn("pending_activation", tunnel_setup.load_state())
                self.assertTrue(tunnel_setup.main(interactive=False))
                with open(config_path, encoding="utf-8") as handle:
                    self.assertIn("\nprotocol: quic\npost-quantum: true\n", handle.read())
                self.assertTrue(tunnel_setup.load_state()["post_quantum"])

                self.assertFalse(tunnel_setup.main(interactive=False, allow_direct=True))
                saved = tunnel_setup.load_state()
                self.assertTrue(saved["pending_activation"])
                self.assertFalse(saved["allow_direct"])
                self.assertEqual(firewall.call_count, 2)
                self.assertTrue(tunnel_setup.main(interactive=False))

                # Migrating an already strict tunnel needs a fresh launch even
                # when the generated ingress and transport YAML are current.
                with open(startup_path, "w", encoding="utf-8") as handle:
                    handle.write(tunnel_setup.SERVICE_STARTUP_CONTENT)
                self.assertTrue(tunnel_setup.main(interactive=False))

                self.assertTrue(tunnel_setup.main(interactive=False, post_quantum=False))
                self.assertFalse(tunnel_setup.load_state()["post_quantum"])
                with open(config_path, encoding="utf-8") as handle:
                    self.assertEqual(handle.read(), tunnel_setup.generate_config_yml(tunnel, sites))
                self.assertEqual(
                    service.call_args_list,
                    [
                        call(restart=True, post_quantum=True), call(restart=True, post_quantum=True),
                        call(restart=False, post_quantum=True), call(restart=False, post_quantum=True),
                        call(restart=True, post_quantum=True), call(restart=True, post_quantum=True),
                        call(restart=True, post_quantum=False),
                    ],
                )

    def test_missing_credentials_fail_before_config_or_service_mutation(self):
        state = {
            "tunnel": {"credentials_file": "/missing/tunnel.json"},
            "sites": [],
            "managed_hostnames": [],
            "hostnames": [],
        }
        with patch.object(tunnel_setup, "check_root"), \
                patch.object(tunnel_setup, "load_state", return_value=state), \
                patch.object(tunnel_setup, "install_cloudflared"), \
                patch.object(tunnel_setup.os.path, "isfile", return_value=False), \
                patch.object(tunnel_setup, "_write_config_file") as write_config, \
                patch.object(tunnel_setup, "install_and_start_service") as ensure_service:
            with self.assertRaisesRegex(ValueError, "credentials are missing"):
                tunnel_setup.main(interactive=False)
        write_config.assert_not_called()
        ensure_service.assert_not_called()

    def test_non_interactive_refresh_writes_validated_config_and_checks_service(self):
        with tempfile.TemporaryDirectory() as tmp:
            config_dir = os.path.join(tmp, "cloudflared")
            nginx_dir = os.path.join(tmp, "sites-enabled")
            os.makedirs(nginx_dir)
            with open(os.path.join(nginx_dir, "site.conf"), "w", encoding="utf-8") as config:
                config.write(
                    "server { listen 80; server_name example.com; }\n"
                    "server { listen 80; server_name panel.example.com; }\n"
                )
            credentials = os.path.join(config_dir, "tunnel.json")
            os.makedirs(config_dir)
            with open(credentials, "w", encoding="utf-8") as credential_file:
                credential_file.write("{}")
            state_path = os.path.join(config_dir, "tunnel-state.json")
            with open(state_path, "w", encoding="utf-8") as state_file:
                json.dump(
                    {
                        "tunnel": {
                            "name": "basaltwater",
                            "id": "tunnel-id",
                            "credentials_file": credentials,
                        },
                        "sites": [{"hostname": "panel.example.com", "service": "http://localhost:80"}],
                    },
                    state_file,
                )

            command_results = [
                SimpleNamespace(returncode=0, stdout="", stderr=""),
                SimpleNamespace(returncode=0, stdout="", stderr=""),
                SimpleNamespace(returncode=0, stdout="not-found", stderr=""),
                SimpleNamespace(returncode=0, stdout="", stderr=""),
                SimpleNamespace(returncode=0, stdout="", stderr=""),
                SimpleNamespace(returncode=0, stdout="active", stderr=""),
            ]
            with patch.object(tunnel_setup, "STATE_FILE", state_path), \
                    patch.object(tunnel_setup, "CONFIG_DIR", config_dir), \
                    patch.object(tunnel_setup, "SERVICE_STARTUP_DROP_IN", os.path.join(tmp, "startup.conf")), \
                    patch.object(tunnel_setup, "NGINX_SITES_DIR", nginx_dir), \
                    patch.object(tunnel_setup, "check_root"), \
                    patch.object(tunnel_setup, "install_cloudflared"), \
                    patch.object(tunnel_setup, "_configure_firewall"), \
                    patch.object(tunnel_setup, "run_command", side_effect=command_results) as run_command:
                self.assertTrue(tunnel_setup.main(interactive=False, hostnames=["EXAMPLE.com."]))

            commands = [item.args[0] for item in run_command.call_args_list]
            self.assertIn(["cloudflared", "--config", os.path.join(config_dir, "config.yml"), "service", "install"], commands)
            self.assertNotIn(["systemctl", "restart", "cloudflared"], commands)

            with open(os.path.join(config_dir, "config.yml"), encoding="utf-8") as config:
                content = config.read()
                self.assertIn('hostname: "example.com"', content)
                self.assertNotIn("panel.example.com", content)
            with open(state_path, encoding="utf-8") as state_file:
                self.assertEqual(json.load(state_file)["sites"][0]["hostname"], "example.com")

    def test_cloudflared_install_uses_signed_apt_repository(self):
        with tempfile.TemporaryDirectory() as tmp:
            keyring = os.path.join(tmp, "cloudflare-main.gpg")
            source = os.path.join(tmp, "cloudflared.list")
            with patch.object(tunnel_setup.shutil, "which", return_value=None), \
                    patch.object(tunnel_setup, "CLOUDFLARE_APT_KEYRING", keyring), \
                    patch.object(tunnel_setup, "CLOUDFLARE_APT_SOURCE", source), \
                    patch.object(
                        tunnel_setup,
                        "run_command",
                        return_value=SimpleNamespace(returncode=0, stdout="", stderr=""),
                    ) as mock_run:
                tunnel_setup.install_cloudflared()

            commands = [mock_call.args[0] for mock_call in mock_run.call_args_list]
            self.assertIn(["apt-get", "install", "-y", *tunnel_setup.APT_LOCK_OPTIONS, "cloudflared"], commands)
            self.assertFalse(any(command[:1] == ["dpkg"] for command in commands))
            with open(source, encoding="utf-8") as source_file:
                self.assertIn("signed-by=", source_file.read())

    def test_installed_cloudflared_repairs_repository_before_checking_for_updates(self):
        for existing_source in (False, True):
            with self.subTest(existing_source=existing_source), tempfile.TemporaryDirectory() as tmp:
                keyring = os.path.join(tmp, "cloudflare-main.gpg")
                source = os.path.join(tmp, "cloudflared.list")
                with open(keyring, "w", encoding="utf-8") as handle:
                    handle.write("expired key")
                if existing_source:
                    with open(source, "w", encoding="utf-8") as handle:
                        handle.write("old repository")

                def command_result(command, **_kwargs):
                    if command[0] == "curl":
                        with open(command[command.index("--output") + 1], "w", encoding="utf-8") as handle:
                            handle.write("current key")
                    if command[:2] == ["apt-get", "update"]:
                        with open(keyring, encoding="utf-8") as handle:
                            self.assertEqual(handle.read(), "current key")
                        with open(source, encoding="utf-8") as handle:
                            self.assertEqual(handle.read(), tunnel_setup.CLOUDFLARE_APT_SOURCE_CONTENT)
                        self.assertIn("APT::Update::Error-Mode=any", command)
                    return SimpleNamespace(returncode=0, stdout="", stderr="")

                with patch.object(tunnel_setup.shutil, "which", side_effect=lambda name: f"/usr/bin/{name}"), \
                        patch.object(tunnel_setup.os.path, "isfile", return_value=True), \
                        patch.object(tunnel_setup, "CLOUDFLARE_APT_KEYRING", keyring), \
                        patch.object(tunnel_setup, "CLOUDFLARE_APT_SOURCE", source), \
                        patch.object(tunnel_setup, "run_command", side_effect=command_result) as commands:
                    tunnel_setup.install_cloudflared()
                self.assertEqual([item.args[0][:2] for item in commands.call_args_list], [
                    ["curl", "--fail"], ["apt-get", "update"], ["apt-get", "install"],
                ])
                self.assertEqual(commands.call_args.args[0][-1], "cloudflared")


class TestCloudflaredPackageActivation(unittest.TestCase):
    def setUp(self):
        self.directory = self.enterContext(tempfile.TemporaryDirectory())
        self.binary = os.path.join(self.directory, "cloudflared")
        self.proc = os.path.join(self.directory, "proc")
        self.exe = os.path.join(self.proc, "123", "exe")
        os.makedirs(os.path.dirname(self.exe))
        with open(self.binary, "w", encoding="utf-8") as handle:
            handle.write("installed executable")
        os.symlink(self.binary, self.exe)
        self.enterContext(patch.object(cloudflared_runtime, "CLOUDFLARED_BINARY", self.binary))
        self.enterContext(patch.object(cloudflared_runtime, "PROC_ROOT", self.proc))
        self.commands = self.enterContext(patch.object(cloudflared_runtime, "run", side_effect=self.command_result))

    def command_result(self, command, **_kwargs):
        if command[1] == "restart":
            os.unlink(self.exe)
            os.symlink(self.binary, self.exe)
        return subprocess.CompletedProcess(command, 0, "LoadState=loaded\nMainPID=123\n", "")

    def replace_package(self):
        old_binary = self.binary + ".old"
        os.rename(self.binary, old_binary)
        os.unlink(self.exe)
        os.symlink(old_binary, self.exe)
        with open(self.binary, "w", encoding="utf-8") as handle:
            handle.write("updated executable")

    def test_updated_package_restarts_and_verifies_the_running_executable(self):
        self.replace_package()
        self.assertTrue(cloudflared_runtime.refresh_cloudflared_service())
        self.assertEqual([item.args[0][1] for item in self.commands.call_args_list], [
            "show", "restart", "is-active", "show",
        ])
        self.assertEqual(self.commands.call_args_list[1].kwargs["timeout"], 240)
        self.assertFalse(cloudflared_runtime.refresh_cloudflared_service())

    def test_current_missing_or_inactive_service_does_not_restart(self):
        self.assertFalse(cloudflared_runtime.refresh_cloudflared_service())
        for output in ("LoadState=not-found\n", "LoadState=loaded\nMainPID=0\n"):
            with self.subTest(output=output):
                self.commands.reset_mock()
                self.commands.side_effect = None
                self.commands.return_value = subprocess.CompletedProcess([], 0, output, "")
                self.assertFalse(cloudflared_runtime.refresh_cloudflared_service())
                self.commands.assert_called_once()
        os.unlink(self.binary)
        self.commands.reset_mock()
        self.assertFalse(cloudflared_runtime.refresh_cloudflared_service())
        self.commands.assert_not_called()

    def test_still_running_old_process_is_retried_after_restart_failure(self):
        self.replace_package()

        def failed_restart(command, **kwargs):
            if command[1] == "restart":
                return subprocess.CompletedProcess(command, 1, "", "restart failed")
            return self.command_result(command, **kwargs)

        self.commands.side_effect = failed_restart
        with self.assertRaisesRegex(RuntimeError, "restart"):
            cloudflared_runtime.refresh_cloudflared_service()
        self.commands.side_effect = self.command_result
        self.assertTrue(cloudflared_runtime.refresh_cloudflared_service())

    def test_restart_that_keeps_the_old_executable_is_rejected(self):
        self.replace_package()
        self.commands.side_effect = None
        self.commands.return_value = subprocess.CompletedProcess([], 0, "LoadState=loaded\nMainPID=123\n", "")
        with self.assertRaisesRegex(RuntimeError, "ExecStart"):
            cloudflared_runtime.refresh_cloudflared_service()

    def test_failed_inspection_or_invalid_pid_cannot_report_success(self):
        self.commands.side_effect = None
        for result in (
            subprocess.CompletedProcess([], 1, "", "systemd unavailable"),
            subprocess.CompletedProcess([], 0, "LoadState=loaded\nMainPID=../bad\n", ""),
        ):
            with self.subTest(result=result):
                self.commands.return_value = result
                with self.assertRaises(RuntimeError):
                    cloudflared_runtime.refresh_cloudflared_service()

    def test_exited_process_or_unreadable_procfs_is_handled(self):
        os.unlink(self.exe)
        self.assertFalse(cloudflared_runtime.refresh_cloudflared_service())
        self.commands.assert_called_once()
        with patch.object(cloudflared_runtime.os, "stat", side_effect=[
            os.stat(self.binary), PermissionError("procfs access denied"),
        ]):
            with self.assertRaises(PermissionError):
                cloudflared_runtime.refresh_cloudflared_service()


if __name__ == "__main__":
    unittest.main()

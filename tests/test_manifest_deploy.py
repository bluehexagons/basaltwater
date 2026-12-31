"""Tests for basaltwater.json manifest deployment wiring (phase 2).

Covers the systemd unit generator, component -> nginx descriptor mapping, the
DeploymentOrchestrator.deploy_manifest flow (with run/service/health mocked),
and that the generated descriptors drive correct nginx config.
"""

from __future__ import annotations

import copy
import io
import json
import os
import shutil
import sqlite3
import struct
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
import urllib.error
import urllib.request
import urllib.response
from itertools import product
from pathlib import Path
from unittest.mock import MagicMock, mock_open, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from lib.atomic_io import exchange_paths
from lib.deployment import DeploymentOrchestrator
from lib.builds.artifacts import create_artifact, unpack_artifact
from lib.builds.protocol import DEFAULT_LIMITS, request_digest
from lib.local_http import open_loopback
from lib.nginx_config import generate_merged_nginx_config
from lib.operation_state import OperationStateError, OperationStateStore
from lib.project_manifest import Component, Manifest, parse_manifest
from lib.state_read import StateReadError
from lib.systemd_service import _SANDBOX, generate_managed_service, run_release_check


def _static_component(**overrides: object) -> Component:
    data = {
        "name": "site",
        "type": "static",
        "domain": "example.com",
        "build": "npm ci && npm run build",
        "output": "dist",
    }
    data.update(overrides)
    return parse_manifest({"version": 1, "components": [data]}).components[0]


def _service_component(**overrides: object) -> Component:
    data = {
        "name": "api",
        "type": "service",
        "domain": "api.example.com",
        "build": "server/build.sh",
        "binary": "server/app",
        "port": 8090,
    }
    data.update(overrides)
    return parse_manifest({"version": 1, "components": [data]}).components[0]


def _prebuilt_elf64(*, interpreter: bool = False, needed_library: bool = False) -> bytes:
    """Build the small static x86-64 ELF shape used by runtime validation tests."""
    header = struct.Struct("<16sHHIQQQIHHHHHH")
    program = struct.Struct("<IIQQQQQQ")
    dynamic_entry = struct.Struct("<qQ")
    load_offset = 0
    dynamic_offset = 0x200
    dynamic_bytes = (
        dynamic_entry.pack(1, 0x1000) + dynamic_entry.pack(0, 0)
        if needed_library else b""
    )
    interpreter_offset = 0x300
    interpreter_bytes = b"/lib64/ld-linux-x86-64.so.2\0" if interpreter else b""
    file_size = max(4096, dynamic_offset + len(dynamic_bytes),
                    interpreter_offset + len(interpreter_bytes))
    programs = [(1, 5, load_offset, 0x400000, 0x400000, file_size, file_size, 0x1000)]
    if needed_library:
        programs.append((2, 6, dynamic_offset, 0x400000 + dynamic_offset,
                         0x400000 + dynamic_offset, len(dynamic_bytes), len(dynamic_bytes), 8))
    if interpreter:
        programs.append((3, 4, interpreter_offset, 0x400000 + interpreter_offset,
                         0x400000 + interpreter_offset, len(interpreter_bytes),
                         len(interpreter_bytes), 1))
    ident = b"\x7fELF" + bytes((2, 1, 1, 0, 0)) + bytes(7)
    contents = bytearray(file_size)
    contents[:64] = header.pack(
        ident, 2, 62, 1, 0x400080, 64, 0, 0, 64, 56, len(programs), 0, 0, 0,
    )
    table = b"".join(program.pack(*item) for item in programs)
    contents[64:64 + len(table)] = table
    contents[dynamic_offset:dynamic_offset + len(dynamic_bytes)] = dynamic_bytes
    contents[interpreter_offset:interpreter_offset + len(interpreter_bytes)] = interpreter_bytes
    return bytes(contents)


def _old_unit_snapshot() -> dict:
    return {'app-example_com-api': {
        'file': {'content': 'old unit', 'mode': 0o640,
                 'uid': os.getuid(), 'gid': os.getgid()},
        'state': {'LoadState': 'loaded', 'ActiveState': 'active',
                  'UnitFileState': 'enabled'},
    }}


class TestLoopbackReadiness(unittest.TestCase):
    @patch.dict(os.environ, {"http_proxy": "http://proxy.invalid:8888", "no_proxy": ""}, clear=True)
    def test_proxy_environment_is_ignored_and_redirects_never_followed(self):
        requests = []

        def respond(_handler, request):
            requests.append(request)
            response = urllib.response.addinfourl(
                io.BytesIO(b""), {"Location": "http://external.invalid/health"},
                request.full_url, 302,
            )
            response.msg = "Found"
            return response

        with patch.object(urllib.request.HTTPHandler, "http_open", respond):
            with self.assertRaises(urllib.error.HTTPError) as caught:
                open_loopback("http://127.0.0.1:8080/health", timeout=1)
        self.assertEqual(caught.exception.code, 302)
        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0].host, "127.0.0.1:8080")
        self.assertFalse(requests[0].has_proxy())

    def test_non_loopback_urls_are_rejected_before_opening(self):
        with patch("urllib.request.build_opener") as opener:
            for url in ("http://example.com/", "http://192.0.2.1/", "file:///etc/passwd", "http://user@127.0.0.1/"):
                with self.subTest(url=url), self.assertRaises(ValueError):
                    open_loopback(url, timeout=1)
            opener.assert_not_called()


class TestGenerateManagedService(unittest.TestCase):
    def test_includes_exec_and_hardening(self):
        unit = generate_managed_service(
            "app-api", "/var/www/site/server/app", "/var/www/site",
            web_user="app-site-api", web_group="app-site-api",
        )
        self.assertIn("ExecStart=/var/www/site/server/app", unit)
        self.assertIn("WorkingDirectory=/var/www/site", unit)
        self.assertIn("User=app-site-api", unit)
        self.assertIn("NoNewPrivileges=true", unit)
        self.assertIn("ProtectSystem=strict", unit)
        self.assertIn("PrivateDevices=true", unit)
        self.assertIn("[Install]", unit)
        self.assertIn("WantedBy=multi-user.target", unit)

    def test_env_file_optional(self):
        without = generate_managed_service("app-api", "/bin/app", "/srv")
        self.assertNotIn("EnvironmentFile=", without)

        with_env = generate_managed_service(
            "app-api", "/bin/app", "/srv", env_file="/opt/app/.env"
        )
        self.assertIn("EnvironmentFile=/opt/app/.env", with_env)

    def test_runtime_environment_is_written_and_escaped(self):
        unit = generate_managed_service(
            "app-api", "/bin/app", "/srv",
            runtime_env={"APP_DATA": "/var/lib/app", "APP_QUOTE": 'a"b'},
        )
        self.assertIn('Environment="APP_DATA=/var/lib/app"', unit)
        self.assertIn('Environment="APP_QUOTE=a\\"b"', unit)

    def test_release_check_shares_the_sandbox_and_reports_its_output(self):
        results = [
            subprocess.CompletedProcess([], 0, "", ""),
            subprocess.CompletedProcess([], 3, "", ""),
            subprocess.CompletedProcess([], 0, "lobby refused\nAuthorization: Bearer hidden-value\n", ""),
        ]
        arguments = ("app-site-api", "/var/www/site/app --check http://127.0.0.1:8090", "/var/www/site",
                     "app-site-api", {"APP_DATA": "/var/lib/app"})
        output = io.StringIO()
        with patch("lib.systemd_service.run", side_effect=results) as run, redirect_stdout(output):
            run_release_check(*arguments)
            with self.assertRaisesRegex(RuntimeError, "exit status 3.*journalctl -u basaltwater-release-check-app-site-api"):
                run_release_check(*arguments)
        argv = run.call_args_list[0].args[0]
        self.assertEqual(argv[argv.index("--") + 1:], ["/var/www/site/app", "--check", "http://127.0.0.1:8090"])
        for expected in ("--uid=app-site-api", "--gid=app-site-api", "--setenv=APP_DATA=/var/lib/app",
                         "--property=RuntimeMaxSec=120", *(f"--property={item}" for item in _SANDBOX)):
            self.assertIn(expected, argv)
        self.assertFalse(any("ReadWritePaths" in item or "EnvironmentFile" in item for item in argv))
        self.assertIn("lobby refused", output.getvalue())
        self.assertNotIn("hidden-value", output.getvalue())

    def test_writable_paths_are_explicit(self):
        unit = generate_managed_service(
            "app-api", "/bin/app", "/srv", writable_paths=["/var/lib/app"]
        )
        self.assertIn("ReadWritePaths=/var/lib/app", unit)

    def test_rejects_systemd_privilege_prefix(self):
        with self.assertRaisesRegex(ValueError, "privilege-control prefixes"):
            generate_managed_service("app-api", "+/bin/sh", "/srv")

    def test_rejects_multiline_unit_values(self):
        with self.assertRaisesRegex(ValueError, "control characters"):
            generate_managed_service(
                "app-api",
                "/bin/true",
                "/srv\nUser=root",
            )


class TestComponentDescriptor(unittest.TestCase):
    def setUp(self):
        self.orch = DeploymentOrchestrator(base_dir="/var/www")

    def test_static_descriptor(self):
        dep = self.orch._component_dep(_static_component(), "/var/www/site")
        self.assertEqual(dep['project_type'], 'static')
        self.assertFalse(dep['spa'])
        self.assertFalse(dep['needs_proxy'])
        self.assertEqual(dep['serve_path'], "/var/www/site/dist")
        self.assertEqual(dep['domain'], "example.com")
        self.assertIsNone(dep['backend_port'])

    def test_static_descriptor_carries_spa_opt_in(self):
        dep = self.orch._component_dep(
            _static_component(spa=True), "/var/www/site"
        )
        self.assertIs(dep['spa'], True)

    def test_godot_descriptor_does_not_expose_spa(self):
        dep = self.orch._component_dep(
            _static_component(type="godot-web"), "/var/www/site"
        )
        self.assertNotIn("spa", dep)

    def test_service_descriptor(self):
        dep = self.orch._component_dep(_service_component(), "/var/www/site")
        self.assertEqual(dep['project_type'], 'service')
        self.assertTrue(dep['needs_proxy'])
        self.assertEqual(dep['backend_port'], 8090)
        self.assertEqual(dep['proxy_port'], 8090)
        self.assertEqual(dep['domain'], "api.example.com")
        self.assertNotIn('api_subdomain', dep)
        self.assertTrue(dep['preserve_path'])

    def test_deploy_domain_placeholder(self):
        dep = self.orch._component_dep(
            _static_component(domain="{{domain}}"), "/var/www/site", "deployed.example"
        )
        self.assertEqual(dep['domain'], "deployed.example")

    def test_service_identity(self):
        unit, user = self.orch._service_identity("/var/www/example_com", _service_component())
        self.assertEqual(unit, "app-example_com-api")
        self.assertEqual(user, "app-example_com-api")

    def test_service_identity_caps_username(self):
        comp = _service_component(name="a-very-long-component-name-indeed")
        unit, user = self.orch._service_identity("/var/www/some_long_app_dir", comp)
        # systemd unit name keeps the full identity; the Linux username is capped.
        self.assertGreater(len(unit), 31)
        self.assertLessEqual(len(user), 31)
        self.assertTrue(user.startswith("app-"))

    def test_working_dir_defaults_to_release(self):
        ctx = self.orch._service_context(_service_component(), "/var/www/site")
        self.assertEqual(ctx['working_dir'], "/var/www/site")

    def test_working_dir_relative_resolved(self):
        comp = _service_component(working_dir="server")
        ctx = self.orch._service_context(comp, "/var/www/site")
        self.assertEqual(ctx['working_dir'], "/var/www/site/server")


class TestServiceContext(unittest.TestCase):
    def setUp(self):
        self.orch = DeploymentOrchestrator(base_dir="/var/www")

    def test_inactive_service_port_is_reserved_for_single_dash_go_flags(self):
        with patch("lib.deployment.os.path.exists", return_value=True), patch(
            "lib.deployment.os.listdir", return_value=["app-stable-server.service"]
        ), patch("builtins.open", mock_open(read_data="ExecStart=/srv/server -port 8123 -stun-port 3478\n")):
            self.assertEqual(self.orch._get_used_ports(), {8123})
            self.assertEqual(self.orch._get_used_ports({"app-stable-server"}), set())

    def test_resolves_binary_working_dir_env_file(self):
        comp = _service_component(
            working_dir="{{release_dir}}/server",
            env_file="{{base_dir}}/{{name}}/.env",
        )
        ctx = self.orch._service_context(comp, "/var/www/shop")
        self.assertEqual(ctx['release_dir'], "/var/www/shop")
        self.assertEqual(ctx['base_dir'], "/var/www")
        self.assertEqual(ctx['port'], "8090")
        self.assertEqual(ctx['binary'], "/var/www/shop/server/app")
        self.assertEqual(ctx['working_dir'], "/var/www/shop/server")
        self.assertEqual(ctx['env_file'], "/var/www/api/.env")
        self.assertEqual(ctx['service_name'], "app-shop-api")
        # Dedicated user and managed dirs.
        self.assertEqual(ctx['web_user'], "app-shop-api")
        self.assertEqual(ctx['web_group'], "app-shop-api")
        self.assertEqual(ctx['shared_dir'], "/var/www/.basaltwater_shared/shop/api")
        self.assertEqual(ctx['data_dir'], "/var/www/.basaltwater_shared/shop/api/data")

    def test_shared_dir_can_be_referenced(self):
        comp = _service_component(env_file="{{shared_dir}}/.env")
        ctx = self.orch._service_context(comp, "/var/www/shop")
        self.assertEqual(ctx['env_file'], "/var/www/.basaltwater_shared/shop/api/.env")

    def test_deploy_domain_available_to_service_templates(self):
        comp = _service_component(domain="{{domain}}", env_file="{{base_dir}}/{{domain}}/.env")
        ctx = self.orch._service_context(comp, "/var/www/shop", "deployed.example")
        self.assertEqual(ctx['domain'], "deployed.example")
        self.assertEqual(ctx['env_file'], "/var/www/deployed.example/.env")

    def test_exec_component_context_has_no_binary(self):
        # With exec (and no binary field), {{binary}} is intentionally absent;
        # referencing it would fail fast at render time.
        comp = _service_component(binary=None, exec="/srv/app --port {{port}}")
        ctx = self.orch._service_context(comp, "/var/www/shop")
        self.assertNotIn('binary', ctx)
        self.assertEqual(ctx['port'], "8090")

    def test_auto_port_assignment_is_persisted(self):
        component = _service_component(port="auto")
        manifest = Manifest(version=1, components=[component])
        with tempfile.TemporaryDirectory() as base_dir:
            orchestrator = DeploymentOrchestrator(base_dir=base_dir)
            dest_path = os.path.join(base_dir, "shop")
            with patch.object(orchestrator, '_get_used_ports', return_value=set()), \
                 patch.object(orchestrator, '_find_free_port', return_value=8123) as find_port:
                resolved = orchestrator._resolve_manifest_ports(manifest, dest_path)
                orchestrator._save_manifest_ports(dest_path, resolved)
                repeated = orchestrator._resolve_manifest_ports(manifest, dest_path)

        self.assertEqual(resolved.components[0].port, 8123)
        self.assertEqual(repeated.components[0].port, 8123)
        find_port.assert_called_once()

    def test_duplicate_fixed_ports_are_rejected(self):
        manifest = Manifest(version=1, components=[
            _service_component(name="one", port=8123),
            _service_component(name="two", port=8123),
        ])
        with patch.object(self.orch, '_get_used_ports', return_value=set()):
            with self.assertRaisesRegex(RuntimeError, "already assigned"):
                self.orch._resolve_manifest_ports(manifest, "/var/www/shop")

    def test_invalid_saved_ports_block_assignment_and_preserve_state(self):
        manifest = Manifest(version=1, components=[_service_component(port='auto')])
        with tempfile.TemporaryDirectory() as base_dir:
            orchestrator = DeploymentOrchestrator(base_dir=base_dir)
            dest_path = os.path.join(base_dir, 'shop')
            state_path = orchestrator._port_state_path(dest_path)
            os.makedirs(os.path.dirname(state_path))
            for content in ('invalid', '[]', '{"api":true}', '{"api":800}',
                            '{"api":70000}', '{"api":8000,"other":8000}'):
                with self.subTest(content=content):
                    with open(state_path, 'w', encoding='utf-8') as handle:
                        handle.write(content)
                    with patch.object(orchestrator, '_find_free_port') as find_port:
                        with self.assertRaises(StateReadError):
                            orchestrator._resolve_manifest_ports(manifest, dest_path)
                    find_port.assert_not_called()
                    with open(state_path, encoding='utf-8') as handle:
                        self.assertEqual(handle.read(), content)

    def test_saved_ports_ignore_predictable_temporary_symlink(self):
        manifest = Manifest(version=1, components=[_service_component(port=8123)])
        with tempfile.TemporaryDirectory() as base_dir:
            orchestrator = DeploymentOrchestrator(base_dir=base_dir)
            dest_path = os.path.join(base_dir, 'shop')
            state_path = orchestrator._port_state_path(dest_path)
            os.makedirs(os.path.dirname(state_path))
            unrelated = os.path.join(base_dir, 'unrelated')
            with open(unrelated, 'w', encoding='utf-8') as handle:
                handle.write('preserve')
            os.symlink(unrelated, state_path + '.tmp')
            orchestrator._save_manifest_ports(dest_path, manifest)
            self.assertEqual(os.stat(state_path).st_mode & 0o777, 0o600)
            with open(unrelated, encoding='utf-8') as handle:
                self.assertEqual(handle.read(), 'preserve')

    def test_health_check_uses_wall_clock_deadline(self):
        component = _service_component(health="/health")
        with patch(
            "lib.deployment.open_loopback",
            side_effect=urllib.error.URLError("not ready"),
        ) as urlopen, patch(
            "time.monotonic",
            side_effect=[100.0, 100.0, 130.0],
        ), patch("time.sleep") as sleep:
            with self.assertRaisesRegex(RuntimeError, "within 30 seconds"):
                self.orch._poll_health(component, timeout=30.0)

        urlopen.assert_called_once()
        request = urlopen.call_args.args[0]
        self.assertEqual(request.full_url, "http://127.0.0.1:8090/health")
        self.assertEqual(request.get_header("X-real-ip"), "127.0.0.1")
        self.assertEqual(urlopen.call_args.kwargs, {"timeout": 3.0})
        sleep.assert_not_called()

    @patch('lib.deployment.run')
    def test_sqlite_backup_uses_online_backup_and_retention(self, mock_run):
        mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
        component = _service_component(
            sqlite_backup="{{data_dir}}/app.sqlite3",
            backup_retention=2,
        )
        with tempfile.TemporaryDirectory() as base_dir:
            orchestrator = DeploymentOrchestrator(base_dir=base_dir)
            dest_path = os.path.join(base_dir, "shop")
            data_dir = orchestrator._component_data_dir(dest_path, component)
            os.makedirs(data_dir)
            database_path = os.path.join(data_dir, "app.sqlite3")
            database = sqlite3.connect(database_path)
            database.execute("CREATE TABLE values_table (value INTEGER)")
            database.execute("INSERT INTO values_table VALUES (7)")
            database.commit()
            database.close()

            orchestrator._backup_component_sqlite(component, dest_path, None)

            backup_dir = os.path.join(orchestrator._component_shared_dir(dest_path, component), "backups")
            backups = os.listdir(backup_dir)
            self.assertEqual(len(backups), 1)
            restored = sqlite3.connect(os.path.join(backup_dir, backups[0]))
            self.assertEqual(restored.execute("SELECT value FROM values_table").fetchone(), (7,))
            restored.close()

    @patch('lib.deployment.run')
    def test_sqlite_backup_refuses_preexisting_temporary_path(self, mock_run):
        mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
        component = _service_component(sqlite_backup="{{data_dir}}/app.sqlite3")
        with tempfile.TemporaryDirectory() as base_dir:
            orchestrator = DeploymentOrchestrator(base_dir=base_dir)
            dest_path = os.path.join(base_dir, "shop")
            data_dir = orchestrator._component_data_dir(dest_path, component)
            backup_dir = os.path.join(
                orchestrator._component_shared_dir(dest_path, component), "backups"
            )
            os.makedirs(data_dir)
            os.makedirs(backup_dir)
            database = sqlite3.connect(os.path.join(data_dir, "app.sqlite3"))
            database.execute("CREATE TABLE values_table (value INTEGER)")
            database.close()
            temporary_path = os.path.join(
                backup_dir, "api_20260102_030405_123456.sqlite3.tmp"
            )
            with open(temporary_path, "w", encoding="utf-8") as handle:
                handle.write("untrusted")

            fixed_datetime = MagicMock()
            fixed_datetime.now.return_value.strftime.return_value = (
                "20260102_030405_123456"
            )
            with patch('lib.deployment.datetime', fixed_datetime):
                with self.assertRaises(FileExistsError):
                    orchestrator._backup_component_sqlite(component, dest_path, None)

            with open(temporary_path, encoding="utf-8") as handle:
                self.assertEqual(handle.read(), "untrusted")

    @patch('lib.deployment.run')
    def test_sqlite_backup_rejects_symlink_outside_managed_state(self, mock_run):
        mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
        component = _service_component(sqlite_backup="{{data_dir}}/app.sqlite3")
        with tempfile.TemporaryDirectory() as base_dir:
            orchestrator = DeploymentOrchestrator(base_dir=base_dir)
            dest_path = os.path.join(base_dir, "shop")
            data_dir = orchestrator._component_data_dir(dest_path, component)
            os.makedirs(data_dir)
            external_database = os.path.join(base_dir, "privileged.sqlite3")
            database = sqlite3.connect(external_database)
            database.execute("CREATE TABLE secret (value TEXT)")
            database.close()
            os.symlink(external_database, os.path.join(data_dir, "app.sqlite3"))

            with self.assertRaisesRegex(RuntimeError, "managed data directory"):
                orchestrator._backup_component_sqlite(component, dest_path, None)

    @patch('lib.deployment.run')
    def test_sqlite_backup_rejects_symlinked_backup_directory(self, mock_run):
        mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
        component = _service_component(sqlite_backup="{{data_dir}}/app.sqlite3")
        with tempfile.TemporaryDirectory() as base_dir:
            orchestrator = DeploymentOrchestrator(base_dir=base_dir)
            dest_path = os.path.join(base_dir, "shop")
            data_dir = orchestrator._component_data_dir(dest_path, component)
            os.makedirs(data_dir)
            database = sqlite3.connect(os.path.join(data_dir, "app.sqlite3"))
            database.execute("CREATE TABLE values_table (value INTEGER)")
            database.close()
            external_dir = os.path.join(base_dir, "external-backups")
            os.makedirs(external_dir)
            os.symlink(
                external_dir,
                os.path.join(orchestrator._component_shared_dir(dest_path, component), "backups"),
            )

            with self.assertRaisesRegex(RuntimeError, "symlinked backup directory"):
                orchestrator._backup_component_sqlite(component, dest_path, None)

    @patch('lib.deployment.create_managed_service')
    @patch('lib.deployment.run')
    def test_service_install_rejects_symlinked_data_directory(
        self, mock_run, mock_service
    ):
        mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
        component = _service_component(binary=None, exec="/bin/true")
        with tempfile.TemporaryDirectory() as base_dir:
            orchestrator = DeploymentOrchestrator(base_dir=base_dir)
            dest_path = os.path.join(base_dir, "shop")
            shared_dir = orchestrator._component_shared_dir(dest_path, component)
            external_dir = os.path.join(base_dir, "external-data")
            os.makedirs(shared_dir)
            os.makedirs(external_dir)
            os.symlink(external_dir, os.path.join(shared_dir, "data"))

            with self.assertRaisesRegex(RuntimeError, "symlinked data directory"):
                orchestrator._install_service_component(component, dest_path)

        mock_service.assert_not_called()

    @patch('lib.deployment.create_managed_service')
    @patch('lib.deployment.run')
    def test_env_file_must_be_read_only_to_service_user(self, mock_run, mock_service):
        component = _service_component(
            binary=None,
            exec="/bin/true",
            env_file="/root/private.env",
        )

        def run_result(command: str, **_kwargs: object) -> MagicMock:
            return MagicMock(
                returncode=1 if " -- test -r " in command else 0,
                stdout="",
                stderr="",
            )

        mock_run.side_effect = run_result
        with tempfile.TemporaryDirectory() as base_dir:
            orchestrator = DeploymentOrchestrator(base_dir=base_dir)
            with self.assertRaisesRegex(RuntimeError, "readable but not writable"):
                orchestrator._install_service_component(
                    component,
                    os.path.join(base_dir, "shop"),
                )

        mock_service.assert_not_called()


class TestNginxIntegration(unittest.TestCase):
    """The descriptors must drive correct per-domain nginx config."""

    def setUp(self):
        self.orch = DeploymentOrchestrator(base_dir="/var/www")

    def test_static_site_served_from_output(self):
        dep = self.orch._component_dep(_static_component(), "/var/www/site")
        cfg = generate_merged_nginx_config("example.com", [dep], enable_https_redirect=False)
        self.assertIn("/var/www/site/dist", cfg)
        self.assertIn("server_name example.com;", cfg)

    def test_manifest_spa_root_nested_routes_and_api_prefix_render_together(self):
        manifest = parse_manifest({
            "version": 1,
            "components": [
                {"name": "site", "type": "static", "domain": "example.com",
                 "output": "dist", "spa": True},
                {"name": "dashboard", "type": "static", "domain": "example.com",
                 "path": "/dashboard", "output": "dashboard-dist", "spa": True},
                {"name": "api", "type": "service", "domain": "example.com",
                 "path": "/v1", "binary": "server/api", "port": 8090},
            ],
        })
        deps = [
            self.orch._component_dep(component, "/var/www/release")
            for component in manifest.components
        ]
        cfg = generate_merged_nginx_config(
            "example.com", deps, enable_https_redirect=False,
        )

        for location, serving in (("/", "root /var/www/release/dist/;"),
                                  ("/dashboard/", "alias /var/www/release/dashboard-dist/;")):
            blocks = cfg.split(f"    location {location} {{")[1:]
            self.assertEqual(len(blocks), 2)  # HTTP origin and HTTPS
            for block in blocks:
                directives = block.split("}", 1)[0]
                self.assertIn(serving, directives)
                self.assertIn("disable_symlinks on;", directives)
        for prefix in ("/", "/dashboard/"):
            self.assertRegex(cfg, rf"try_files \$uri \$uri\.html \$uri/ {prefix}\$spa_entry_\w+ =404;")
        self.assertIn("location /v1/ {", cfg)
        self.assertIn("proxy_pass http://127.0.0.1:8090;", cfg)
        self.assertLess(
            cfg.index("location /dashboard/ {"), cfg.index("location /v1/ {")
        )
        self.assertLess(cfg.index("location /v1/ {"), cfg.index("location / {"))

    def test_service_reverse_proxied_to_loopback_port(self):
        dep = self.orch._component_dep(_service_component(), "/var/www/site")
        cfg = generate_merged_nginx_config("api.example.com", [dep], enable_https_redirect=False)
        self.assertIn("proxy_pass http://127.0.0.1:8090", cfg)
        self.assertIn("if (-f /var/www/site/.basaltwater-pending-checks) { return 503; }", cfg)
        self.assertIn("open_file_cache off;", cfg)
        self.assertIn("server_name api.example.com;", cfg)

    def test_service_subpath_preserves_request_uri(self):
        dep = self.orch._component_dep(
            _service_component(domain="example.com", path="/api"), "/var/www/site"
        )
        cfg = generate_merged_nginx_config("example.com", [dep], enable_https_redirect=False)
        self.assertIn("location /api/", cfg)
        self.assertIn("proxy_pass http://127.0.0.1:8090;", cfg)
        self.assertEqual(cfg.count("if (-f /var/www/site/.basaltwater-pending-checks)"), 4)
        with self.assertRaises(ValueError):
            generate_merged_nginx_config("example.com", [{**dep, "dest_path": "/var/www/bad;path"}])

    def test_duplicate_resolved_routes_are_rejected(self):
        manifest = Manifest(
            version=1,
            components=[
                _static_component(name="first", domain="{{domain}}"),
                _static_component(name="second", domain="example.com"),
            ],
        )

        with self.assertRaisesRegex(RuntimeError, "both declare example.com/"):
            self.orch._validate_manifest_routes(manifest, "example.com")

    def test_internal_services_do_not_claim_nginx_routes(self):
        manifest = Manifest(
            version=1,
            components=[
                _service_component(name="worker", domain="example.com", reverse_proxy=False),
                _static_component(name="site", domain="example.com"),
            ],
        )

        self.orch._validate_manifest_routes(manifest, "example.com")


class TestManifestBuildToolchains(unittest.TestCase):
    def setUp(self):
        self.orch = DeploymentOrchestrator(base_dir="/var/www")

    @patch('lib.deployment.run')
    def test_build_loads_app_scoped_node_and_python_tools(self, mock_run):
        mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
        with tempfile.TemporaryDirectory() as source, tempfile.TemporaryDirectory() as build_home:
            nvm_dir = os.path.join(build_home, ".nvm")
            os.makedirs(nvm_dir)
            with open(os.path.join(nvm_dir, "nvm.sh"), "w", encoding="utf-8") as handle:
                handle.write("# nvm")

            component = _static_component(build="npm run build")
            with patch.object(self.orch, "_build_home", return_value=build_home):
                self.orch._run_component_build(component, source, "build-example")

        command = mock_run.call_args.args[0]
        self.assertIn(f"export NVM_DIR={nvm_dir}", command)
        self.assertIn(os.path.join(build_home, ".local", "bin"), command)
        self.assertIn("/usr/local/go/bin", command)

    @patch('lib.deployment.run')
    @patch('common.common_steps.install_or_update_uv')
    @patch('common.common_steps.install_node_for_user')
    def test_prepares_detected_toolchains_once(
        self, mock_install_node, mock_install_uv, mock_run
    ):
        mock_run.return_value = MagicMock(returncode=0, stdout="v24.22.1", stderr="")
        with tempfile.TemporaryDirectory() as source, tempfile.TemporaryDirectory() as build_home:
            for filename in ("package.json", "pyproject.toml", ".nvmrc"):
                with open(os.path.join(source, filename), "w", encoding="utf-8") as handle:
                    handle.write("{}" if filename != ".nvmrc" else "24.22.1\n")

            def install_node(_user: str, home: str) -> None:
                os.makedirs(os.path.join(home, ".nvm"), exist_ok=True)
                with open(os.path.join(home, ".nvm", "nvm.sh"), "w", encoding="utf-8"):
                    pass

            def install_uv(home: str, username: str) -> bool:
                uv_dir = os.path.join(home, ".local", "bin")
                os.makedirs(uv_dir, exist_ok=True)
                with open(os.path.join(uv_dir, "uv"), "w", encoding="utf-8"):
                    pass
                return True

            mock_install_node.side_effect = install_node
            mock_install_uv.side_effect = install_uv
            with patch.object(self.orch, "_build_home", return_value=build_home):
                self.orch._prepare_build_toolchain(source, "build-example")
                self.orch._prepare_build_toolchain(source, "build-example")

        mock_install_node.assert_called_once_with("build-example", build_home)
        mock_install_uv.assert_called_once_with(build_home, username="build-example")
        self.assertEqual(
            sum("node install" in call.args[0] for call in mock_run.call_args_list),
            2,
        )


class TestDeployManifest(unittest.TestCase):
    def setUp(self):
        self.base_dir = tempfile.mkdtemp(prefix="manifest_base_")
        self.source = tempfile.mkdtemp(prefix="manifest_src_")
        self.orch = DeploymentOrchestrator(base_dir=self.base_dir)
        unit_dir = os.path.join(self.base_dir, 'units')
        os.makedirs(unit_dir)
        units = patch('lib.deployment.SYSTEMD_UNIT_DIR', unit_dir)
        units.start()
        self.addCleanup(units.stop)
        self.unit_state = {
            'LoadState': 'loaded', 'ActiveState': 'inactive',
            'SubState': 'dead', 'UnitFileState': 'enabled',
        }
        inspection = patch('lib.unit_transaction.run', side_effect=lambda command, **kwargs:
                           MagicMock(returncode=0, stdout='\n'.join(
                               f'{key}={value}' for key, value in self.unit_state.items())))
        self.inspect_run = inspection.start()
        self.addCleanup(inspection.stop)

        # A repo with a static site and a service, plus the artifacts a build
        # would have produced (so the binary-exists check passes).
        manifest = {
            "version": 1,
            "components": [
                {"name": "site", "type": "static", "domain": "example.com",
                 "build": "npm run build", "output": "dist"},
                {"name": "api", "type": "service", "domain": "api.example.com",
                 "build": "server/build.sh", "binary": "server/app",
                 "env_file": "/opt/app/.env",
                 "runtime_env": {"APP_DATA": "{{data_dir}}/app.sqlite3"},
                 "port": 8090, "health": "/health"},
            ],
        }
        with open(os.path.join(self.source, "basaltwater.json"), "w") as f:
            json.dump(manifest, f)
        os.makedirs(os.path.join(self.source, "dist"))
        with open(os.path.join(self.source, "dist", "index.html"), "w") as f:
            f.write("<html></html>")
        os.makedirs(os.path.join(self.source, "server"))
        with open(os.path.join(self.source, "server", "app"), "wb") as f:
            f.write(_prebuilt_elf64())
        os.chmod(os.path.join(self.source, "server", "app"), 0o755)
        with open(os.path.join(self.source, "basaltwater.json")) as f:
            self.manifest: Manifest = parse_manifest(json.load(f))

    def tearDown(self):
        for path in (self.base_dir, self.source):
            if os.path.exists(path):
                shutil.rmtree(path)

    def _operation_marker_path(self) -> str:
        return os.path.join(
            self.base_dir,
            ".basaltwater_shared",
            "example_com",
            "manifest-operation.json",
        )

    def _prebuilt_request(self) -> dict:
        return {
            "schema": 1,
            "request_id": "a" * 32,
            "project": "shop",
            "source": {
                "revision": "b" * 40,
                "snapshot_sha256": "c" * 64,
                "manifest_sha256": "d" * 64,
            },
            "platform": {
                "os": "linux",
                "architecture": "x86_64",
                "baseline": "debian-13",
            },
            "components": [
                {
                    "name": "site",
                    "type": "static",
                    "artifacts": ["dist"],
                    "commands": ["npm run build"],
                    "env": {},
                },
                {
                    "name": "api",
                    "type": "service",
                    "artifacts": ["server/app"],
                    "commands": ["server/build.sh"],
                    "env": {},
                },
            ],
            "limits": dict(DEFAULT_LIMITS),
        }

    def _package_prebuilt(self, request: dict | None = None) -> tuple[dict, str, dict]:
        request = request or self._prebuilt_request()
        bundle_path = os.path.join(self.base_dir, "release.bwa")
        artifact = create_artifact(self.source, request, bundle_path)
        return request, bundle_path, artifact

    def _deploy_prebuilt(self, request: dict, bundle_path: str, digest: str):
        staging_root = os.path.join(self.base_dir, "artifact-staging")
        os.makedirs(staging_root, mode=0o700, exist_ok=True)
        os.chmod(staging_root, 0o700)
        return self.orch.deploy_prebuilt(
            manifest=self.manifest,
            artifact_path=bundle_path,
            build_request=request,
            artifact_sha256=digest,
            domain="example.com",
            path="/",
            git_url="https://git.example.com/shop.git",
            staging_root=staging_root,
            target_platform=request["platform"],
        )

    def test_service_unit_snapshot_failure_aborts_closed(self):
        with patch("lib.deployment.os.path.isdir", return_value=True), patch(
            "lib.deployment.os.listdir",
            return_value=["app-example_com-api.service"],
        ), patch("lib.deployment.snapshot_unit_file", side_effect=PermissionError("denied")):
            with self.assertRaisesRegex(RuntimeError, "Could not snapshot managed"):
                self.orch._app_unit_snapshots(
                    os.path.join(self.base_dir, "example_com")
                )

    @patch('lib.deployment.run')
    def test_stop_requires_unit_to_be_inactive(self, mock_run):
        mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
        for active, substate in (('active', 'running'), ('activating', 'auto-restart')):
            with self.subTest(active=active, substate=substate):
                self.unit_state.update(ActiveState=active, SubState=substate)
                mock_run.reset_mock()
                with self.assertRaisesRegex(RuntimeError, "remained active or restarting"):
                    self.orch._stop_app_unit("app-example_com-api")
                mock_run.assert_called_once_with(
                    'systemctl stop app-example_com-api.service',
                    check=False, capture_output=True,
                )

    @patch('lib.deployment.run')
    def test_stop_accepts_only_quiescent_states(self, mock_run):
        for active, substate in (('inactive', 'dead'), ('failed', 'failed')):
            with self.subTest(active=active):
                self.unit_state.update(ActiveState=active, SubState=substate)
                self.assertFalse(self.orch._stop_app_unit('app-example_com-api'))
        mock_run.assert_not_called()

    @patch('lib.deployment.run')
    def test_stop_rejects_busy_or_uninspectable_units(self, mock_run):
        for state in (
            {'ActiveState': 'activating', 'SubState': 'start'},
            {'ActiveState': 'deactivating', 'SubState': 'stop'},
            {'LoadState': 'error'},
        ):
            with self.subTest(state=state):
                previous = self.unit_state.copy()
                self.unit_state.update(state)
                with self.assertRaisesRegex(RuntimeError, 'busy or uninspectable'):
                    self.orch._stop_app_unit('app-example_com-api')
                self.unit_state = previous
        mock_run.assert_not_called()

    @patch('lib.deployment.run')
    def test_restart_requires_unit_to_be_active(self, mock_run):
        mock_run.side_effect = [
            MagicMock(returncode=0, stdout="", stderr=""),
            MagicMock(returncode=3, stdout="", stderr=""),
        ]

        with self.assertRaisesRegex(RuntimeError, "not active after restart"):
            self.orch._restart_app_units(["app-example_com-api"])

    @patch.object(DeploymentOrchestrator, '_poll_health')
    @patch('lib.deployment.create_managed_service')
    @patch('lib.deployment.save_deployment_metadata')
    @patch('lib.deployment.run')
    def test_deploys_all_components(self, mock_run, mock_meta, mock_service, mock_health):
        mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")

        pending = os.path.join(self.base_dir, "example_com", ".basaltwater-pending-checks")
        mock_health.side_effect = lambda _component: self.assertTrue(os.path.isfile(pending))
        deps = self.orch.deploy_manifest(
            manifest=self.manifest,
            source_path=self.source,
            domain="example.com",
            path="/",
            git_url="https://git.example.com/shop.git",
            commit_hash="abc123",
            keep_source=True,
        )

        dest = os.path.join(self.base_dir, "example_com")

        self.assertFalse(os.path.exists(pending))
        # One descriptor per component, with the right shapes.
        self.assertEqual(len(deps), 2)
        by_domain = {d['domain']: d for d in deps}
        self.assertEqual(by_domain['example.com']['serve_path'], os.path.join(dest, "dist"))
        self.assertFalse(by_domain['example.com']['needs_proxy'])
        self.assertEqual(by_domain['api.example.com']['backend_port'], 8090)
        self.assertTrue(by_domain['api.example.com']['needs_proxy'])

        # Service was installed under its app-scoped name, as its dedicated user,
        # with the resolved binary path and env_file.
        mock_service.assert_called_once()
        args, kwargs = mock_service.call_args
        self.assertEqual(args[0], "app-example_com-api")           # service name
        self.assertEqual(args[1], os.path.join(dest, "server", "app"))  # exec_start
        self.assertEqual(args[3], "app-example_com-api")           # web_user (dedicated)
        self.assertEqual(args[4], "app-example_com-api")           # web_group
        self.assertEqual(kwargs['env_file'], "/opt/app/.env")
        self.assertEqual(
            kwargs['writable_paths'],
            [os.path.join(self.base_dir, ".basaltwater_shared", "example_com", "api", "data")],
        )
        self.assertEqual(
            kwargs['runtime_env'],
            {"APP_DATA": os.path.join(self.base_dir, ".basaltwater_shared", "example_com", "api", "data", "app.sqlite3")},
        )
        mock_health.assert_called_once()

        # The managed, service-owned data dir was created outside the release.
        data_dir = os.path.join(self.base_dir, ".basaltwater_shared", "example_com", "api", "data")
        self.assertTrue(os.path.isdir(data_dir))
        ownership_commands = [call.args[0] for call in mock_run.call_args_list]
        self.assertTrue(any("chown root:root" in command for command in ownership_commands))
        self.assertFalse(any("chown -R" in command and ".basaltwater_shared" in command
                             for command in ownership_commands))
        # A dedicated service user was ensured (id lookup attempted).
        self.assertTrue(any("id app-example_com-api" in c.args[0] for c in mock_run.call_args_list))

        # Both build commands ran at the release root.
        build_cmds = [c.args[0] for c in mock_run.call_args_list if "&&" in c.args[0]]
        self.assertTrue(any("npm run build" in c for c in build_cmds))
        self.assertTrue(any("server/build.sh" in c for c in build_cmds))

        # Metadata persisted, and the deployed tree is in place.
        mock_meta.assert_called_once()
        self.assertTrue(os.path.exists(os.path.join(dest, "basaltwater.json")))
        self.assertFalse(os.path.exists(self._operation_marker_path()))

    @patch.object(DeploymentOrchestrator, '_poll_health')
    @patch('lib.deployment.create_managed_service')
    @patch('lib.deployment.save_deployment_metadata')
    @patch('lib.deployment.run')
    def test_prebuilt_bundle_verifies_and_activates_static_and_service_exports(
        self, mock_run, mock_meta, mock_service, _mock_health,
    ):
        mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
        request, bundle_path, artifact = self._package_prebuilt()
        with open(bundle_path, "rb") as handle:
            bundle_before = handle.read()

        with patch.object(
            self.orch, "_ensure_build_user", side_effect=AssertionError("build user setup ran"),
        ), patch.object(
            self.orch, "_prepare_build_toolchain", side_effect=AssertionError("toolchain setup ran"),
        ), patch.object(
            self.orch, "_run_component_build", side_effect=AssertionError("repository command ran"),
        ):
            deps = self._deploy_prebuilt(request, bundle_path, artifact["sha256"])

        destination = os.path.join(self.base_dir, "example_com")
        self.assertEqual(len(deps), 2)
        self.assertTrue(os.path.isfile(os.path.join(destination, "dist", "index.html")))
        self.assertTrue(os.access(os.path.join(destination, "server", "app"), os.X_OK))
        self.assertEqual(
            [dep["project_type"] for dep in deps],
            ["static", "service"],
        )
        self.assertFalse(any(
            isinstance(call.args[0], str) and "chown -R build-" in call.args[0]
            for call in mock_run.call_args_list
        ))
        mock_meta.assert_called_once_with(
            destination, "https://git.example.com/shop.git", request["source"]["revision"],
        )
        with open(bundle_path, "rb") as handle:
            self.assertEqual(handle.read(), bundle_before)
        with open(self._operation_marker_path() + ".last.json", encoding="utf-8") as handle:
            operation = json.load(handle)["operation"]
        self.assertEqual(operation["context"]["commit"], request["source"]["revision"])
        self.assertEqual(operation["context"]["artifact_request_id"], request["request_id"])
        self.assertEqual(
            operation["context"]["artifact_request_sha256"], request_digest(request),
        )
        self.assertEqual(operation["context"]["artifact_sha256"], artifact["sha256"])

    def test_prebuilt_input_platform_and_digest_errors_precede_deployment_mutations(self):
        request, bundle_path, artifact = self._package_prebuilt()
        staging_root = os.path.join(self.base_dir, "artifact-staging")
        os.makedirs(staging_root, mode=0o700)
        os.chmod(staging_root, 0o700)
        wrong_inputs = copy.deepcopy(request)
        wrong_inputs["components"][0]["commands"] = ["npm run publish"]
        cases = (
            ("manifest inputs", wrong_inputs, request["platform"], artifact["sha256"], "inputs"),
            ("platform", request, {**request["platform"], "baseline": "debian-12"}, artifact["sha256"], "platform"),
            ("digest", request, request["platform"], "0" * 64, "checksum"),
        )

        for label, candidate, platform, digest, expected_error in cases:
            with self.subTest(label=label), patch.object(
                self.orch, "_open_deployment_lock",
            ) as open_lock, patch.object(
                self.orch, "_ensure_build_user",
            ) as build_user, patch.object(
                self.orch, "_prepare_build_toolchain",
            ) as toolchain, patch.object(
                self.orch, "_run_component_build",
            ) as build, patch("lib.deployment.run") as run:
                with self.assertRaisesRegex(ValueError, expected_error):
                    self.orch.deploy_prebuilt(
                        self.manifest, bundle_path, candidate, digest,
                        "example.com", "/", "https://git.example.com/shop.git",
                        staging_root=staging_root,
                        target_platform=platform,
                    )
                open_lock.assert_not_called()
                build_user.assert_not_called()
                toolchain.assert_not_called()
                build.assert_not_called()
                run.assert_not_called()
                self.assertFalse(os.path.exists(os.path.join(self.base_dir, ".basaltwater_shared")))
                self.assertFalse(os.path.exists(os.path.join(self.base_dir, "example_com")))

    def test_prebuilt_runtime_refusals_precede_activation(self):
        runtime_refusals = (
            ("interpreter", _prebuilt_elf64(interpreter=True), None, "interpreter"),
            ("dynamic dependency", _prebuilt_elf64(needed_library=True), None, "shared ELF library"),
            ("non-ELF", b"#!/bin/sh\n" + bytes(100), None, "not ELF"),
            (
                "unsupported platform", _prebuilt_elf64(),
                {"os": "linux", "architecture": "x86_64", "baseline": "debian-12"},
                "only linux/x86_64/debian-13",
            ),
        )

        for label, executable, platform, expected_error in runtime_refusals:
            with self.subTest(label=label):
                with open(os.path.join(self.source, "server", "app"), "wb") as handle:
                    handle.write(executable)
                bundle_path = os.path.join(self.base_dir, "release.bwa")
                if os.path.exists(bundle_path):
                    os.unlink(bundle_path)
                request = self._prebuilt_request()
                if platform is not None:
                    request["platform"] = platform
                request, bundle_path, artifact = self._package_prebuilt(request)
                with patch.object(self.orch, "_deploy_manifest_common") as deploy, patch.object(
                    self.orch, "_open_deployment_lock",
                ) as open_lock, patch("lib.deployment.run") as run, patch(
                    "lib.deployment.create_managed_service",
                ) as create_service:
                    with self.assertRaisesRegex(ValueError, expected_error):
                        self._deploy_prebuilt(request, bundle_path, artifact["sha256"])

                deploy.assert_not_called()
                open_lock.assert_not_called()
                run.assert_not_called()
                create_service.assert_not_called()
                self.assertFalse(os.path.exists(self._operation_marker_path()))
                self.assertFalse(os.path.exists(os.path.join(self.base_dir, "example_com")))

    def test_prebuilt_runtime_checks_final_release_path_literalness(self):
        request, bundle_path, artifact = self._package_prebuilt()
        self.orch.base_dir = self.base_dir + "%"
        with patch.object(self.orch, "_deploy_manifest_common") as deploy, patch.object(
            self.orch, "_open_deployment_lock",
        ) as open_lock:
            with self.assertRaisesRegex(ValueError, "release path"):
                self._deploy_prebuilt(request, bundle_path, artifact["sha256"])

        deploy.assert_not_called()
        open_lock.assert_not_called()

    @patch.object(DeploymentOrchestrator, '_poll_health')
    @patch('lib.deployment.create_managed_service')
    @patch('lib.deployment.run')
    def test_prebuilt_missing_export_does_not_stop_existing_service(
        self, mock_run, _mock_service, _mock_health,
    ):
        mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
        request, bundle_path, artifact = self._package_prebuilt()
        original_unpack = unpack_artifact

        def remove_static_export(bundle, job, destination, *, expected_sha256):
            descriptor = original_unpack(
                bundle, job, destination, expected_sha256=expected_sha256,
            )
            shutil.rmtree(os.path.join(destination, "dist"))
            return descriptor

        snapshots = _old_unit_snapshot()
        with patch.object(self.orch, "_app_unit_snapshots", return_value=snapshots), patch.object(
            self.orch, "_stop_app_unit", return_value=True,
        ) as stop_unit, patch(
            "lib.deployment.unpack_artifact", side_effect=remove_static_export,
        ):
            with self.assertRaisesRegex(RuntimeError, "static output not found"):
                self._deploy_prebuilt(request, bundle_path, artifact["sha256"])

        stop_unit.assert_not_called()
        self.assertFalse(os.path.exists(self._operation_marker_path()))

    @patch('lib.deployment.run')
    def test_prebuilt_health_failure_restores_previous_release_and_unit(self, mock_run):
        mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
        site, api = self.manifest.components
        site.build = []
        site.spa = True
        api.build = ["CGO_ENABLED=0 go build -o server/app ./server"]
        api.domain = "example.com"
        api.path = "/api"
        api.env_file = None
        api.runtime_env = {"PORT": "{{port}}", "HOST": "127.0.0.1"}
        request = self._prebuilt_request()
        for component, inputs in zip(self.manifest.components, request["components"]):
            inputs["commands"] = list(component.build)
        request, bundle_path, artifact = self._package_prebuilt(request)
        active = os.path.join(self.base_dir, "example_com")
        previous_files = {
            os.path.join(active, "dist", "index.html"): b"previous frontend",
            os.path.join(active, "server", "app"): _prebuilt_elf64() + b"previous API",
        }
        neighbor_root = os.path.join(self.base_dir, "neighbor")
        neighbor_file = os.path.join(neighbor_root, "dist", "index.html")
        previous_files[neighbor_file] = b"retained neighbor"
        for filename, contents in previous_files.items():
            os.makedirs(os.path.dirname(filename), exist_ok=True)
            with open(filename, "wb") as handle:
                handle.write(contents)
        os.chmod(os.path.join(active, "server", "app"), 0o755)

        unit_name = "app-example_com-api.service"
        unit_path = os.path.join(self.base_dir, "units", unit_name)
        old_content = generate_managed_service(
            unit_name.removesuffix(".service"), os.path.join(active, "server", "app"), active,
            web_user="app-example_com-api", web_group="app-example_com-api",
            description="basaltwater.json service: api",
            runtime_env={"PORT": "8090", "HOST": "127.0.0.1"},
            writable_paths=[self.orch._component_data_dir(active, api)],
        ) + "# previous unit\n"
        with open(unit_path, "w", encoding="utf-8") as handle:
            handle.write(old_content)
        os.chmod(unit_path, 0o640)
        previous_stat = os.stat(unit_path)
        unit_snapshots = {
            "app-example_com-api": {
                "file": {
                    "content": old_content,
                    "mode": 0o640,
                    "uid": previous_stat.st_uid,
                    "gid": previous_stat.st_gid,
                },
                "state": {
                    "LoadState": "loaded",
                    "ActiveState": "active",
                    "UnitFileState": "enabled",
                },
            },
        }

        def write_rejected_unit(*args, **kwargs):
            with open(unit_path, "w", encoding="utf-8") as handle:
                handle.write(generate_managed_service(*args, **kwargs))
            os.chmod(unit_path, 0o644)

        def reject_candidate(component):
            self.assertTrue(os.path.isfile(os.path.join(active, ".basaltwater-pending-checks")))
            self.assertFalse(os.path.exists(os.path.join(neighbor_root, ".basaltwater-pending-checks")))
            self.assertEqual((component.name, component.path, component.health), ("api", "/api", "/health"))
            # Prove the candidate reached health verification after replacing
            # both exports, while the neighbor kept serving its old release.
            for relative in (os.path.join("dist", "index.html"), os.path.join("server", "app")):
                with open(os.path.join(active, relative), "rb") as deployed, open(
                    os.path.join(self.source, relative), "rb",
                ) as candidate:
                    self.assertEqual(deployed.read(), candidate.read())
            with open(neighbor_file, "rb") as handle:
                self.assertEqual(handle.read(), previous_files[neighbor_file])
            raise RuntimeError("health check failed")

        active_state = {
            "LoadState": "loaded", "ActiveState": "active", "UnitFileState": "enabled",
        }
        with patch.object(self.orch, "_app_unit_snapshots", return_value=unit_snapshots), patch.object(
            self.orch, "_stop_app_unit", return_value=True,
        ), patch.object(
            self.orch, "_get_used_ports", return_value=set(),
        ), patch(
            "lib.deployment.inspect_unit_state", return_value=active_state,
        ), patch(
            "lib.deployment.create_managed_service", side_effect=write_rejected_unit,
        ), patch.object(
            self.orch, "_poll_health", side_effect=reject_candidate,
        ) as health, patch.object(
            self.orch, "_run_component_build", side_effect=AssertionError("target build ran"),
        ), patch("lib.deployment.save_deployment_metadata") as metadata:
            with self.assertRaisesRegex(RuntimeError, "health check failed"):
                self._deploy_prebuilt(request, bundle_path, artifact["sha256"])

        health.assert_called_once()
        self.assertFalse(os.path.exists(os.path.join(active, ".basaltwater-pending-checks")))
        metadata.assert_not_called()
        for filename, contents in previous_files.items():
            with self.subTest(filename=filename), open(filename, "rb") as handle:
                self.assertEqual(handle.read(), contents)
        self.assertTrue(os.access(os.path.join(active, "server", "app"), os.X_OK))
        with open(unit_path, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), old_content)
        self.assertEqual(os.stat(unit_path).st_mode & 0o777, 0o640)
        commands = [call.args[0] for call in mock_run.call_args_list]
        self.assertIn("systemctl enable app-example_com-api.service", commands)
        self.assertIn("systemctl restart app-example_com-api.service", commands)
        self.assertFalse(any("neighbor" in command for command in commands))
        self.assertFalse(os.path.exists(self._operation_marker_path()))
        with open(self._operation_marker_path() + ".last.json", encoding="utf-8") as handle:
            self.assertEqual(json.load(handle)["outcome"], "rolled_back")

    @patch.object(DeploymentOrchestrator, '_poll_health')
    @patch('lib.deployment.create_managed_service')
    @patch('lib.deployment.save_deployment_metadata')
    @patch('lib.deployment.run')
    def test_stops_old_service_before_sqlite_backup(
        self, mock_run, _mock_meta, _mock_service, _mock_health
    ):
        mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
        events = []

        def stop_unit(_unit_name):
            events.append("stop")
            return True

        def backup_database(_component, _dest_path, _domain):
            events.append("backup")

        with patch.object(
            self.orch,
            '_app_unit_snapshots',
            return_value=_old_unit_snapshot(),
        ), patch.object(
            self.orch,
            '_stop_app_unit',
            side_effect=stop_unit,
        ), patch.object(
            self.orch,
            '_backup_component_sqlite',
            side_effect=backup_database,
        ):
            self.orch.deploy_manifest(
                manifest=self.manifest,
                source_path=self.source,
                domain="example.com",
                path="/",
                git_url="https://git.example.com/shop.git",
                commit_hash="abc123",
                keep_source=True,
            )

        self.assertEqual(events, ["stop", "backup"])

    @patch.object(DeploymentOrchestrator, '_poll_health')
    @patch('lib.deployment.create_managed_service')
    @patch('lib.deployment.save_deployment_metadata')
    @patch('lib.deployment.run')
    def test_build_failure_aborts(self, mock_run, mock_meta, mock_service, mock_health):
        # Fail only the build command; systemctl/chown calls succeed.
        def run_side_effect(cmd, *a, **k):
            if "npm run build" in cmd:
                return MagicMock(returncode=1, stdout="", stderr="boom")
            return MagicMock(returncode=0, stdout="", stderr="")
        mock_run.side_effect = run_side_effect

        with self.assertRaises(RuntimeError) as ctx:
            self.orch.deploy_manifest(
                manifest=self.manifest, source_path=self.source,
                domain="example.com", path="/",
                git_url="https://git.example.com/shop.git", commit_hash="abc123",
                keep_source=True,
            )
        self.assertIn("build failed", str(ctx.exception))
        self.assertFalse(os.path.exists(self._operation_marker_path()))

    @patch.object(
        DeploymentOrchestrator,
        '_run_component_build',
        side_effect=KeyboardInterrupt,
    )
    @patch('lib.deployment.run')
    def test_interruption_leaves_marker_for_next_invocation(
        self, mock_run, _mock_build
    ):
        mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")

        with self.assertRaises(KeyboardInterrupt):
            self.orch.deploy_manifest(
                manifest=self.manifest,
                source_path=self.source,
                domain="example.com",
                path="/",
                git_url="https://git.example.com/shop.git",
                commit_hash="abc123",
                keep_source=True,
            )

        record = OperationStateStore(self._operation_marker_path()).load()
        self.assertIsNotNone(record)
        self.assertEqual(record.phase, "building")
        self.assertIn("staging_path", record.context)

        with self.assertRaisesRegex(OperationStateError, "Unfinished manifest_deploy"):
            self.orch.deploy_manifest(
                manifest=self.manifest,
                source_path=self.source,
                domain="example.com",
                path="/",
                git_url="https://git.example.com/shop.git",
                commit_hash="abc123",
                keep_source=True,
            )

    @patch.object(DeploymentOrchestrator, '_poll_health')
    @patch('lib.deployment.create_managed_service')
    @patch('lib.deployment.save_deployment_metadata')
    @patch('lib.deployment.run')
    def test_build_failure_preserves_active_release(self, mock_run, mock_meta, mock_service, mock_health):
        active = os.path.join(self.base_dir, "example_com")
        os.makedirs(active)
        marker = os.path.join(active, "active-release.txt")
        with open(marker, "w", encoding="utf-8") as handle:
            handle.write("still serving")

        def run_side_effect(cmd, *a, **k):
            if "npm run build" in cmd:
                return MagicMock(returncode=1, stdout="", stderr="broken build")
            return MagicMock(returncode=0, stdout="", stderr="")

        mock_run.side_effect = run_side_effect

        with self.assertRaises(RuntimeError):
            self.orch.deploy_manifest(
                manifest=self.manifest, source_path=self.source,
                domain="example.com", path="/",
                git_url="https://git.example.com/shop.git", commit_hash="abc123",
                keep_source=True,
            )

        self.assertTrue(os.path.exists(marker))
        self.assertEqual(
            [name for name in os.listdir(self.base_dir) if name.startswith(".example_com.build-")],
            [],
        )

    @patch.object(DeploymentOrchestrator, '_poll_health')
    @patch('lib.deployment.create_managed_service')
    @patch('lib.deployment.save_deployment_metadata')
    @patch('lib.deployment.run')
    def test_missing_binary_aborts(self, mock_run, mock_meta, mock_service, mock_health):
        mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
        os.remove(os.path.join(self.source, "server", "app"))

        with self.assertRaises(RuntimeError) as ctx:
            self.orch.deploy_manifest(
                manifest=self.manifest, source_path=self.source,
                domain="example.com", path="/",
                git_url="https://git.example.com/shop.git", commit_hash="abc123",
                keep_source=True,
            )
        self.assertIn("binary not found", str(ctx.exception))
        self.assertFalse(
            any("systemctl stop" in call.args[0] for call in mock_run.call_args_list)
        )

    @patch.object(DeploymentOrchestrator, '_poll_health')
    @patch('lib.deployment.create_managed_service')
    @patch('lib.deployment.save_deployment_metadata')
    @patch('lib.deployment.run')
    def test_missing_static_output_aborts_before_service_stop(
        self, mock_run, _mock_meta, _mock_service, _mock_health
    ):
        mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
        shutil.rmtree(os.path.join(self.source, "dist"))

        with self.assertRaisesRegex(RuntimeError, "static output not found"):
            self.orch.deploy_manifest(
                manifest=self.manifest,
                source_path=self.source,
                domain="example.com",
                path="/",
                git_url="https://git.example.com/shop.git",
                commit_hash="abc123",
                keep_source=True,
            )

        self.assertFalse(
            any("systemctl stop" in call.args[0] for call in mock_run.call_args_list)
        )

    def test_final_static_output_rejections_preserve_active_site(self):
        active = Path(self.base_dir, "example_com", "frontend", "dist")
        active.mkdir(parents=True)
        previous = active / "index.html"
        previous.write_text("previous release")
        previous_inode = previous.stat().st_ino
        self.manifest.components[0].output = "frontend/dist"
        for relative, kind in (
            ("frontend", "directory link"), ("frontend", "regular"),
            ("frontend/dist", "directory link"), ("frontend/dist", "regular"),
            ("frontend/dist/current", "directory link"), ("frontend/dist/leaf", "file link"),
            ("frontend/dist/dangling", "dangling"), ("frontend/dist/asset", "hard link"),
            ("frontend/dist/assets/pipe", "fifo"),
        ):
            with self.subTest(relative=relative, kind=kind):
                def build(component, workspace, *_):
                    if component.name != "api":
                        return
                    # The last component can change an earlier component's output.
                    member = Path(workspace, relative)
                    member.parent.mkdir(parents=True, exist_ok=True)
                    if kind == "directory link":
                        member.symlink_to(active.parent if relative == "frontend" else active,
                                          target_is_directory=True)
                    elif kind in {"file link", "dangling"}:
                        member.symlink_to(previous if kind == "file link" else "absent")
                    elif kind == "hard link":
                        os.link(previous, member)
                    elif kind == "fifo":
                        os.mkfifo(member)
                    else:
                        member.write_text("file where a directory was selected")

                with (
                    patch("lib.deployment.run", return_value=MagicMock(returncode=0)),
                    patch.object(self.orch, "_get_used_ports", return_value=set()),
                    patch.object(self.orch, "_app_unit_snapshots", return_value=_old_unit_snapshot()),
                    patch.object(self.orch, "_run_component_build", side_effect=build),
                    patch.object(self.orch, "_stop_app_unit") as stop,
                    patch("lib.deployment.rename_path_durable") as activate,
                    self.assertRaisesRegex(ValueError, "real directory|link or special|hard link"),
                ):
                    self.orch.deploy_manifest(self.manifest, self.source, "example.com", "/",
                                              "url", "revision", keep_source=True)
                stop.assert_not_called()
                activate.assert_not_called()
                self.assertEqual(previous.read_text(), "previous release")
                self.assertEqual(previous.stat().st_ino, previous_inode)
                self.assertFalse(Path(self._operation_marker_path()).exists())
                self.assertEqual(list(Path(self.base_dir).glob(".example_com.*-*")), [])

    def test_snapshot_keeps_public_bytes_independent_and_preserves_service_layout(self):
        self.manifest.components.insert(1, _static_component(
            name="guide", path="/guide", output="frontend/../dist/guide/", spa=True,
        ))
        self.manifest.components.insert(2, _static_component(
            name="game", type="godot-web", path="/play", output="exports/web",
        ))
        retained_file = None

        def build(component, workspace, *_):
            nonlocal retained_file
            if component.name != "api":
                return
            root = Path(workspace)
            (root / "dist/guide").mkdir()
            (root / "dist/guide/index.html").write_text("nested guide")
            export = root / "exports/web"
            export.mkdir(parents=True)
            for filename, data in (("index.html", b"game"), ("index.js", b"script"),
                                   ("index.wasm", b"\x00asm"), ("index.pck", b"GDPC")):
                (export / filename).write_bytes(data)
            (root / "server/current").symlink_to("app")
            os.link(root / "server/app", root / "server/cached-app")
            retained_file = (root / "dist/index.html").open("r+b")
            self.addCleanup(retained_file.close)

        with (
            patch("lib.deployment.run", return_value=MagicMock(returncode=0)),
            patch.object(self.orch, "_get_used_ports", return_value=set()),
            patch.object(self.orch, "_run_component_build", side_effect=build),
            patch.object(self.orch, "_install_service_component") as install,
        ):
            site, guide, game, api = self.orch.deploy_manifest(
                self.manifest, self.source, "example.com", "/", "url", "revision", keep_source=True,
            )
        install.assert_called_once()
        self.assertIsNotNone(retained_file)
        retained_file.write(b"later build write")
        retained_file.flush()
        served = Path(site["serve_path"], "index.html")
        self.assertNotEqual(served.stat().st_ino, os.fstat(retained_file.fileno()).st_ino)
        self.assertEqual(served.read_text(), "<html></html>")
        self.assertEqual((served.stat().st_mode | served.parent.stat().st_mode) & 0o022, 0)
        self.assertEqual(Path(guide["serve_path"], "index.html").read_text(), "nested guide")
        self.assertEqual(game["project_type"], "godot-web")
        self.assertEqual(Path(game["serve_path"], "index.wasm").read_bytes(), b"\x00asm")
        executable = Path(api["dest_path"], "server/current")
        self.assertEqual(executable.readlink(), Path("app"))
        self.assertTrue(os.access(executable, os.X_OK))
        self.assertEqual(executable.read_bytes(), _prebuilt_elf64())

    def test_root_snapshot_restored_on_finalization_failure(self):
        manifest = Manifest(version=1, components=[_static_component(output=".")])
        arguments = (manifest, self.source, None, "/current", "url", "revision")
        source_file = Path(self.source, "index.html")
        source_file.write_text("previous")
        with (
            patch("lib.deployment.run", return_value=MagicMock(returncode=0)),
            patch.object(self.orch, "_get_used_ports", return_value=set()),
        ):
            dep, = self.orch.deploy_manifest(*arguments, keep_source=True)
            served = Path(dep["serve_path"], "index.html")
            self.assertEqual(served.parent, Path(self.base_dir, "current"))
            self.assertFalse(served.parent.is_symlink())
            previous = served.stat()
            source_file.write_text("replacement")

            def reject(*_):
                self.assertEqual(served.read_text(), "replacement")
                raise OSError("metadata unavailable")

            with (
                patch("lib.deployment.save_deployment_metadata", side_effect=reject),
                self.assertRaisesRegex(OSError, "metadata unavailable"),
            ):
                self.orch.deploy_manifest(*arguments, keep_source=True)
        self.assertEqual(served.read_text(), "previous")
        self.assertTrue(os.path.samestat(previous, served.stat()))

    def test_current_link_at_end_of_build_is_preserved(self):
        manifest = Manifest(version=1, components=[_static_component(output="dist")])
        current = Path(self.base_dir, "current")
        previous = Path(self.base_dir, "previous")
        previous.mkdir()
        (previous / "index.html").write_text("previous")
        with (
            patch("lib.deployment.run", return_value=MagicMock(returncode=0)),
            patch.object(self.orch, "_get_used_ports", return_value=set()),
            patch.object(self.orch, "_run_component_build", side_effect=lambda *_: current.symlink_to(previous)),
            patch("lib.deployment.rename_path_durable") as activate,
            self.assertRaisesRegex(ValueError, "not a link"),
        ):
            self.orch.deploy_manifest(manifest, self.source, None, "/current", "url", "revision", keep_source=True)
        activate.assert_not_called()
        self.assertEqual(current.readlink(), previous)
        self.assertEqual((previous / "index.html").read_text(), "previous")

    def test_linked_release_ancestor_refuses_before_staging(self):
        linked = Path(self.base_dir, "linked")
        linked.symlink_to(self.source, target_is_directory=True)
        self.orch.base_dir = str(linked / "www")
        with patch("lib.deployment.run") as command, self.assertRaisesRegex(ValueError, "symlink"):
            self.orch.deploy_manifest(self.manifest, self.source + "/dist", "example.com", "/",
                                      "url", "revision", keep_source=True)
        command.assert_not_called()
        self.assertFalse(Path(self.source, "www").exists())

    @patch.object(DeploymentOrchestrator, '_poll_health')
    @patch('lib.deployment.create_managed_service')
    @patch('lib.deployment.save_deployment_metadata')
    @patch('lib.deployment.run')
    def test_non_executable_binary_aborts_before_service_stop(
        self, mock_run, _mock_meta, _mock_service, _mock_health
    ):
        mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
        os.chmod(os.path.join(self.source, "server", "app"), 0o644)

        with self.assertRaisesRegex(RuntimeError, "binary is not executable"):
            self.orch.deploy_manifest(
                manifest=self.manifest,
                source_path=self.source,
                domain="example.com",
                path="/",
                git_url="https://git.example.com/shop.git",
                commit_hash="abc123",
                keep_source=True,
            )

        self.assertFalse(
            any("systemctl stop" in call.args[0] for call in mock_run.call_args_list)
        )

    @patch.object(DeploymentOrchestrator, '_poll_health')
    @patch('lib.deployment.create_managed_service', side_effect=RuntimeError("service failed"))
    @patch('lib.deployment.save_deployment_metadata')
    @patch('lib.deployment.run')
    def test_service_failure_restores_previous_release(
        self, mock_run, mock_meta, _mock_service, _mock_health
    ):
        active_checks = 0

        def run_side_effect(command, *args, **kwargs):
            nonlocal active_checks
            del args, kwargs
            if "is-active --quiet" in command:
                active_checks += 1
                return MagicMock(
                    returncode=0 if active_checks == 1 else 3,
                    stdout="",
                    stderr="",
                )
            return MagicMock(returncode=0, stdout="", stderr="")

        mock_run.side_effect = run_side_effect
        active = os.path.join(self.base_dir, "example_com")
        os.makedirs(active)
        marker = os.path.join(active, "previous.txt")
        with open(marker, "w", encoding="utf-8") as handle:
            handle.write("previous")

        with self.assertRaisesRegex(RuntimeError, "service failed"):
            self.orch.deploy_manifest(
                manifest=self.manifest,
                source_path=self.source,
                domain="example.com",
                path="/",
                git_url="https://git.example.com/shop.git",
                commit_hash="abc123",
                keep_source=True,
            )

        self.assertTrue(os.path.exists(marker))
        mock_meta.assert_not_called()
        self.assertFalse(os.path.exists(self._operation_marker_path()))

    @patch.object(
        DeploymentOrchestrator,
        '_app_unit_snapshots',
        return_value=_old_unit_snapshot(),
    )
    @patch.object(DeploymentOrchestrator, '_poll_health')
    @patch('lib.deployment.create_managed_service')
    @patch('lib.deployment.save_deployment_metadata')
    @patch('lib.deployment.run')
    def test_stop_failure_aborts_before_release_activation(
        self,
        mock_run,
        mock_meta,
        mock_service,
        _mock_health,
        _mock_snapshots,
    ):
        self.unit_state.update(ActiveState='active', SubState='running')
        active = os.path.join(self.base_dir, "example_com")
        os.makedirs(active)
        marker = os.path.join(active, "previous.txt")
        with open(marker, "w", encoding="utf-8") as handle:
            handle.write("previous")

        def run_side_effect(command, *args, **kwargs):
            del args, kwargs
            return MagicMock(
                returncode=1 if "systemctl stop" in command else 0,
                stdout="",
                stderr="permission denied" if "systemctl stop" in command else "",
            )

        mock_run.side_effect = run_side_effect

        with self.assertRaisesRegex(RuntimeError, "Could not stop"):
            self.orch.deploy_manifest(
                manifest=self.manifest,
                source_path=self.source,
                domain="example.com",
                path="/",
                git_url="https://git.example.com/shop.git",
                commit_hash="abc123",
                keep_source=True,
            )

        self.assertTrue(os.path.exists(marker))
        mock_service.assert_not_called()
        mock_meta.assert_not_called()

    @patch.object(
        DeploymentOrchestrator,
        '_poll_health',
    )
    @patch('lib.deployment.create_managed_service', side_effect=RuntimeError("service failed"))
    @patch('lib.deployment.save_deployment_metadata')
    @patch('lib.deployment.run')
    def test_rollback_stop_failure_is_reported_after_release_restore(
        self, mock_run, mock_meta, _mock_service, _mock_health
    ):
        self.unit_state.update(ActiveState='active', SubState='running')
        active = os.path.join(self.base_dir, "example_com")
        os.makedirs(active)
        marker = os.path.join(active, "previous.txt")
        with open(marker, "w", encoding="utf-8") as handle:
            handle.write("previous")

        def run_side_effect(command, *args, **kwargs):
            del args, kwargs
            return MagicMock(
                returncode=1 if "systemctl stop" in command else 0,
                stdout="",
                stderr="permission denied" if "systemctl stop" in command else "",
            )

        mock_run.side_effect = run_side_effect

        with self.assertRaisesRegex(RuntimeError, "service recovery was incomplete"):
            self.orch.deploy_manifest(
                manifest=self.manifest,
                source_path=self.source,
                domain="example.com",
                path="/",
                git_url="https://git.example.com/shop.git",
                commit_hash="abc123",
                keep_source=True,
            )

        self.assertTrue(os.path.exists(marker))
        mock_meta.assert_not_called()
        record = OperationStateStore(self._operation_marker_path()).load()
        self.assertIsNotNone(record)
        self.assertEqual(record.status, "recovery_required")
        self.assertTrue(record.context["errors"])

    @patch.object(DeploymentOrchestrator, '_poll_health')
    @patch('lib.deployment.create_managed_service')
    @patch('lib.deployment.save_deployment_metadata')
    @patch('lib.deployment.run')
    def test_reverse_proxy_false_omits_nginx_descriptor(
        self, mock_run, _mock_meta, _mock_service, _mock_health
    ):
        mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
        self.manifest.components[1].reverse_proxy = False

        deps = self.orch.deploy_manifest(
            manifest=self.manifest,
            source_path=self.source,
            domain="example.com",
            path="/",
            git_url="https://git.example.com/shop.git",
            commit_hash="abc123",
            keep_source=True,
        )

        self.assertEqual([dep["domain"] for dep in deps], ["example.com"])

    @patch('lib.deployment.run')
    def test_release_move_failures_preserve_previous_release_or_recovery_marker(self, mock_run):
        mock_run.return_value = MagicMock(returncode=0, stdout='', stderr='')
        manifest = Manifest(version=1, components=[self.manifest.components[0]])
        real_rename = os.rename
        with tempfile.TemporaryDirectory() as unit_dir:
            for fail_restore, swap in product((False, True), (exchange_paths, lambda first, second: False)):
                with self.subTest(fail_restore=fail_restore, swap=swap), tempfile.TemporaryDirectory() as base:
                    failures: list[str] = []
                    orchestrator = DeploymentOrchestrator(base_dir=base)
                    active = os.path.join(base, 'example_com')
                    os.makedirs(active)
                    with open(os.path.join(active, 'previous.txt'), 'w') as handle:
                        handle.write('previous')

                    def rename(source, target):
                        # Without a swap this publishes the candidate. After one it names the backup.
                        if '.build-' in source and (fail_restore or not failures) or (
                            fail_restore and '.previous-' in source
                        ):
                            failures.append(source)
                            raise OSError('release move failed')
                        return real_rename(source, target)

                    with patch('lib.deployment.SYSTEMD_UNIT_DIR', unit_dir), patch(
                        'lib.deployment.exchange_paths', side_effect=swap,
                    ), patch('lib.deployment.os.rename', side_effect=rename):
                        with self.assertRaisesRegex(
                            RuntimeError if fail_restore else OSError,
                            'recovery was incomplete' if fail_restore else 'release move failed',
                        ):
                            orchestrator.deploy_manifest(manifest, self.source, 'example.com',
                                                         '/', 'url', 'hash', keep_source=True)
                    marker_path = os.path.join(base, '.basaltwater_shared', 'example_com',
                                               'manifest-operation.json')
                    if fail_restore:
                        record = OperationStateStore(marker_path).load()
                        self.assertEqual(record.status, 'recovery_required')
                        self.assertTrue(os.path.isfile(os.path.join(
                            record.context['backup_path'], 'previous.txt',
                        )))
                    else:
                        self.assertFalse(os.path.exists(marker_path))
                        self.assertTrue(os.path.isfile(os.path.join(active, 'previous.txt')))

    @patch('lib.deployment.run')
    def test_pre_activation_status_failure_keeps_previous_inactive_unit_stopped(self, mock_run):
        snapshots = _old_unit_snapshot()
        snapshots['app-example_com-api']['state']['ActiveState'] = 'inactive'
        self.inspect_run.side_effect = [RuntimeError('inspection failed'), MagicMock(
            stdout='\n'.join(f'{key}={value}' for key, value in self.unit_state.items()),
        )]
        mock_run.return_value = MagicMock(returncode=0, stdout='', stderr='')
        with patch.object(self.orch, '_app_unit_snapshots', return_value=snapshots):
            with self.assertRaisesRegex(RuntimeError, 'inspection failed'):
                self.orch.deploy_manifest(self.manifest, self.source, 'example.com',
                                          '/', 'url', 'hash', keep_source=True)
        self.assertFalse(any('systemctl restart' in call.args[0]
                             for call in mock_run.call_args_list))
        self.assertFalse(os.path.exists(self._operation_marker_path()))

    @patch('lib.deployment.run')
    def test_failed_activation_restores_inactive_disabled_unit(self, mock_run):
        mock_run.side_effect = lambda command, **kwargs: MagicMock(
            returncode=3 if 'is-active --quiet' in command else 0,
            stdout='', stderr='',
        )
        active = os.path.join(self.base_dir, 'example_com')
        os.makedirs(active)
        with open(os.path.join(active, 'previous.txt'), 'w') as handle:
            handle.write('previous')
        previous_state = {'LoadState': 'loaded', 'ActiveState': 'inactive',
                          'UnitFileState': 'disabled'}
        with tempfile.TemporaryDirectory() as unit_dir:
            unit_path = os.path.join(unit_dir, 'app-example_com-api.service')
            old_content = generate_managed_service(
                'app-example_com-api', '/bin/true', active,
                description='basaltwater.json service: api',
            )
            with open(unit_path, 'w') as handle:
                handle.write(old_content)
            os.chmod(unit_path, 0o640)

            def fail_activation(*args, **kwargs):
                with open(unit_path, 'w') as handle:
                    handle.write(old_content.replace('ExecStart=/bin/true', 'ExecStart=/bin/false'))
                os.chmod(unit_path, 0o644)
                raise RuntimeError('activation failed')

            with patch('lib.deployment.SYSTEMD_UNIT_DIR', unit_dir), patch(
                'lib.deployment.inspect_unit_state', return_value=previous_state,
            ), patch('lib.deployment.create_managed_service', side_effect=fail_activation):
                with self.assertRaisesRegex(RuntimeError, 'activation failed'):
                    self.orch.deploy_manifest(self.manifest, self.source, 'example.com',
                                              '/', 'url', 'hash', keep_source=True)
            with open(unit_path) as handle:
                self.assertEqual(handle.read(), old_content)
            self.assertEqual(os.stat(unit_path).st_mode & 0o777, 0o640)
        commands = [call.args[0] for call in mock_run.call_args_list]
        self.assertFalse(any('systemctl enable' in cmd or 'systemctl restart' in cmd
                             for cmd in commands))
        self.assertIn('systemctl disable app-example_com-api.service', commands)
        self.assertFalse(os.path.exists(self._operation_marker_path()))
        self.assertTrue(os.path.exists(os.path.join(active, 'previous.txt')))

    @patch('lib.deployment.create_managed_service', side_effect=RuntimeError('activation failed'))
    @patch('lib.deployment.run')
    def test_unit_restore_io_failure_retains_recovery_state(self, mock_run, _mock_service):
        mock_run.side_effect = lambda command, **kwargs: MagicMock(
            returncode=3 if 'is-active --quiet' in command else 0,
            stdout='', stderr='',
        )
        active = os.path.join(self.base_dir, 'example_com')
        os.makedirs(active)
        with open(os.path.join(active, 'previous.txt'), 'w') as handle:
            handle.write('previous')
        with patch.object(self.orch, '_restore_app_units', side_effect=OSError('disk full')):
            with self.assertRaisesRegex(RuntimeError, 'recovery was incomplete'):
                self.orch.deploy_manifest(self.manifest, self.source, 'example.com',
                                          '/', 'url', 'hash', keep_source=True)
        record = OperationStateStore(self._operation_marker_path()).load()
        self.assertEqual(record.status, 'recovery_required')
        self.assertTrue(os.path.isdir(record.context['failed_path']))
        self.assertTrue(os.path.isfile(os.path.join(
            os.path.dirname(self._operation_marker_path()), 'manifest-units.previous.json',
        )))
        self.assertTrue(os.path.exists(os.path.join(active, 'previous.txt')))


if __name__ == "__main__":
    unittest.main()

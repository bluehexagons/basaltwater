"""Browser context separation and existing-version-only provisioning checks."""

from __future__ import annotations

import argparse
from contextlib import redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import ssl
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import call, patch

from lib import t3_preview
from lib.agent import browser as agent_browser, cli as agent_cli
from lib.agent.readiness import build_agent_readiness_record


class TestAgentBrowser(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.project = self.root / "project"
        self.project.mkdir()
        self.managed = self.root / "managed"
        self.mcp = self.root / "mcp"
        self.enterContext(patch.object(agent_browser, "PLAYWRIGHT_STABLE_ROOT", str(self.managed)))
        self.enterContext(patch.object(agent_browser, "PLAYWRIGHT_ROOT", str(self.mcp)))
        self.node = self.root / "node"
        self.node.write_text("node placeholder")
        self.node.chmod(0o755)
        self.enterContext(patch.object(agent_browser, "SERVICE_NODE", str(self.node)))
        self.enterContext(patch.object(agent_browser, "verify_service_node"))
        self.enterContext(patch.object(agent_browser, "select_node", return_value=SimpleNamespace(executable=str(self.node))))
        self.which = self.enterContext(patch.object(agent_browser.shutil, "which", side_effect=lambda name: str(self.node) if name == "node" else None))
        self.execute = self.enterContext(patch.object(agent_browser, "run_command"))
        self.enterContext(patch.object(agent_browser, "browser_registrations", return_value={"codex": False, "opencode": False}))

    def package(self, root: Path, version: str, name: str = "playwright") -> Path:
        module = root / "node_modules" / name
        module.mkdir(parents=True)
        (module / "package.json").write_text(json.dumps({"name": name, "version": version}))
        (module / "cli.js").write_text("existing CLI")
        return module

    def managed_package(self, *, stable: bool) -> Path:
        prefix = self.managed if stable else self.mcp
        version = "1.2.3" if stable else "1.2.4-alpha"
        package_version = version if stable else "0.1.2"
        release = prefix / "releases" / package_version
        tool = "@playwright/test" if stable else "@playwright/mcp"
        runtime = self.package(release, version)
        self.package(release, version, "playwright-core")
        installer = self.package(release, package_version, tool)
        dependencies = {"playwright": version}
        if not stable:
            dependencies["playwright-core"] = version
        (installer / "package.json").write_text(json.dumps({
            "name": tool, "version": package_version, "dependencies": dependencies,
        }))
        (release / "package-lock.json").write_text(json.dumps({"packages": {
            f"node_modules/{name}": {"version": value, "integrity": "sha512-" + "A" * 86 + "=="}
            for name, value in ((tool, package_version), ("playwright", version), ("playwright-core", version))
        }}))
        (prefix / "current").symlink_to(release.relative_to(prefix))
        return runtime

    def smoke(self, engine: str = "firefox") -> subprocess.CompletedProcess:
        return subprocess.CompletedProcess([], 0, json.dumps({"healthy": True, "engine": engine, "browser_version": "140.0"}), "")

    def test_discovery_distinguishes_all_contexts_without_browser_execution(self) -> None:
        self.package(self.managed, "1.60.0")
        self.package(self.project, "1.57.2")
        self.which.side_effect = lambda name: "/usr/bin/firefox-esr" if name == "firefox-esr" else None
        self.execute.return_value = subprocess.CompletedProcess([], 0, "Mozilla Firefox 140.0esr", "")
        result = agent_browser.browser_context_inventory(str(self.project))
        contexts = {(item["context"], item["engine"]): item for item in result}
        self.assertEqual(contexts[("managed", "chromium")]["playwright_version"], "1.60.0")
        self.assertEqual(contexts[("managed", "chromium")]["readiness"], "runtime-version-mismatch")
        self.assertEqual(contexts[("project", "firefox")]["playwright_version"], "1.57.2")
        self.assertEqual(contexts[("interactive-desktop", "firefox")]["readiness"], "unverified")
        self.assertIsNone(contexts[("collaborative-preview", "unknown")]["network_origin"])
        self.assertEqual(contexts[("interactive-desktop", "firefox")]["browser_version"], "Mozilla Firefox 140.0esr")
        self.assertIsNone(contexts[("managed", "firefox")]["launchable"])
        self.assertFalse(contexts[("managed", "firefox")]["mcp_registered"])
        self.assertFalse(contexts[("managed", "firefox")]["application_tested"])
        self.assertEqual(self.execute.call_args.args[0], ["/usr/bin/firefox-esr", "--version"])

    def test_flatpak_only_firefox_discovery_does_not_claim_launch_or_esr(self) -> None:
        self.which.side_effect = lambda name: "/usr/bin/flatpak" if name == "flatpak" else None
        self.execute.side_effect = lambda argv, **kwargs: subprocess.CompletedProcess(
            [], 0 if argv[-1] == "org.mozilla.firefox" else 1, "144.0", "")
        result = agent_browser.desktop_firefox_inventory()
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["installation"], "flatpak")
        self.assertEqual(result[0]["browser_version"], "144.0")
        self.assertEqual(result[0]["channel"], "unknown")
        self.assertTrue(result[0]["discovered"])
        self.assertIsNone(result[0]["launchable"])
        self.assertFalse(result[0]["application_tested"])
        self.assertEqual(result[0]["launch_argv"], ["/usr/bin/flatpak", "run", "org.mozilla.firefox"])

    def test_engine_doctor_reports_installable_browser_when_desktop_is_missing(self) -> None:
        for engine in ("chromium", "firefox"):
            with (self.subTest(engine=engine), patch.object(agent_browser, "is_cachyos", return_value=False),
                  patch.object(agent_browser, "get_os_id", return_value="debian")):
                result = agent_browser.check_browser(engine, "project", str(self.project))
                agent_browser._doctor_options(result, str(self.project))
                self.assertFalse(result["desktop"][0]["discovered"])
                self.assertEqual(result["desktop_provisioning_argv"], ["basaltw", "local", "browser", engine, "--no-default"])
        with patch.object(agent_browser, "get_os_id", return_value="fedora"):
            result = agent_browser.check_browser("chromium", "project", str(self.project))
            agent_browser._doctor_options(result, str(self.project))
            self.assertNotIn("desktop_provisioning_argv", result)
        self.execute.assert_not_called()

    def test_manifest_finds_native_chromium_and_flatpak_librewolf_in_their_engines(self) -> None:
        self.which.side_effect = {"flatpak": "/usr/bin/flatpak", "chromium": "/usr/bin/chromium"}.get
        self.execute.side_effect = lambda argv, **kwargs: subprocess.CompletedProcess(
            [], 1 if argv[-1] == "org.mozilla.firefox" else 0, "123.0", "")
        desktop = {item["application"]: item for item in agent_browser.browser_context_inventory(str(self.project))
                   if item["context"] == "interactive-desktop" and item["discovered"]}
        self.assertEqual(desktop["chromium"]["engine"], "chromium")
        self.assertEqual(desktop["librewolf"]["engine"], "firefox")
        self.assertEqual(desktop["librewolf"]["launch_argv"], ["/usr/bin/flatpak", "run", "io.gitlab.librewolf-community"])
        self.assertTrue(all(item["launchable"] is None for item in desktop.values()))

    def test_failed_flatpak_probe_never_claims_firefox_discovery(self) -> None:
        self.which.side_effect = lambda name: "/usr/bin/flatpak" if name == "flatpak" else None
        for failure in (subprocess.CompletedProcess([], 1, "", "not installed"), OSError("failed"), agent_browser.CommandTimeoutError("flatpak", 5)):
            with self.subTest(failure=failure):
                self.execute.side_effect = failure if isinstance(failure, Exception) else None
                self.execute.return_value = failure
                self.assertFalse(agent_browser.desktop_firefox_inventory()[0]["discovered"])

    def test_legacy_cache_directory_does_not_establish_runtime_readiness(self) -> None:
        (self.project / ".cache/ms-playwright/firefox-1234").mkdir(parents=True)
        result = agent_browser.browser_context_inventory(str(self.project))
        self.assertTrue(all(item["readiness"] == "runtime-missing" for item in result if item.get("headless")))
        self.execute.assert_not_called()

    def test_project_doctor_uses_selected_installed_version_and_cache(self) -> None:
        self.package(self.managed, "1.60.0")
        module = self.package(self.project, "1.57.2")
        self.execute.return_value = self.smoke()
        with patch.dict(os.environ, {"PLAYWRIGHT_BROWSERS_PATH": "0", "NODE_OPTIONS": "--require=preload", "NODE_PATH": "/global/modules", "NODE_EXTRA_CA_CERTS": "/trusted/ca.pem"}):
            result = agent_browser.check_browser("firefox", "project", str(self.project))
        self.assertTrue(result["healthy"])
        self.assertTrue(result["rendering_verified"])
        self.assertFalse(result["application_verified"])
        self.assertEqual(result["playwright_version"], "1.57.2")
        command = self.execute.call_args.args[0]
        self.assertEqual(command[0], str(self.node))
        self.assertEqual(command[-2:], [str(module), "firefox"])
        environment = self.execute.call_args.kwargs["env"]
        self.assertEqual(environment["PLAYWRIGHT_BROWSERS_PATH"], "0")
        self.assertEqual(environment["NODE_EXTRA_CA_CERTS"], "/trusted/ca.pem")
        self.assertNotIn("NODE_OPTIONS", environment)
        self.assertNotIn("NODE_PATH", environment)

    def test_optional_install_only_downloads_selected_engine_then_verifies(self) -> None:
        module = self.package(self.project, "1.57.2", "@playwright/test")
        source_files = [self.project / "package.json", self.project / "pnpm-lock.yaml"]
        for source in source_files:
            source.write_text("unchanged source")
        self.execute.side_effect = [subprocess.CompletedProcess([], 0, "download complete", ""), self.smoke()]
        with patch.dict(os.environ, {"TMPDIR": ""}), patch.object(agent_browser.sys, "platform", "linux"):
            result = agent_browser.check_browser("firefox", "project", str(self.project), install=True)
        self.assertTrue(result["ok"])
        self.assertTrue(result["payload_install_completed"])
        calls = self.execute.call_args_list
        self.assertEqual(calls[0].args[0], [str(self.node), str(module / "cli.js"), "install", "firefox"])
        self.assertEqual(calls[0].kwargs["env"]["PLAYWRIGHT_SKIP_BROWSER_GC"], "1")
        self.assertEqual(calls[1].args[0][-1], "firefox")
        self.assertEqual([step.kwargs["env"]["TMPDIR"] for step in calls], ["/var/tmp", "/var/tmp"])
        self.assertTrue(all(source.read_text() == "unchanged source" for source in source_files))

    def test_managed_environment_uses_fixed_cache_without_changing_project_cache(self) -> None:
        with patch.dict(os.environ, {"PLAYWRIGHT_BROWSERS_PATH": "/project/cache", "TMPDIR": "/private/scratch"}):
            result = agent_browser._environment("managed")
            self.assertEqual(os.environ["PLAYWRIGHT_BROWSERS_PATH"], "/project/cache")
        self.assertEqual(result["PLAYWRIGHT_BROWSERS_PATH"], os.path.expanduser("~/.cache/ms-playwright"))
        self.assertEqual(result["TMPDIR"], "/private/scratch")

    def test_managed_version_mismatch_never_installs_or_launches(self) -> None:
        self.package(self.managed, "1.60.0")
        for install in (False, True):
            with self.subTest(install=install):
                result = agent_browser.check_browser("firefox", "managed", None, install=install)
                self.assertEqual(result["issue"], "runtime_version_mismatch")
                self.assertEqual(result["playwright_version"], "1.60.0")
                self.assertIsNone(result["launchable"])
        self.execute.assert_not_called()

    def test_unknown_registration_is_preserved_in_inventory_and_doctor(self) -> None:
        self.managed_package(stable=False)
        self.execute.return_value = self.smoke()
        with patch.object(agent_browser, "browser_registrations", return_value={"codex": None, "opencode": False}):
            inventory = agent_browser.browser_context_inventory(str(self.project))
            result = agent_browser.check_browser("firefox", "managed-mcp", None)
        self.assertTrue(result["healthy"])
        self.assertIsNone(result["mcp_registered"])
        self.assertTrue(all(item["mcp_registered"] is None for item in inventory if item["context"] == "managed-mcp"))

    def test_stable_and_mcp_checks_use_distinct_modules_and_versions(self) -> None:
        stable = self.managed_package(stable=True)
        mcp = self.managed_package(stable=False)
        self.execute.return_value = self.smoke()
        for context, module, prerelease in (("managed", stable, False), ("managed-mcp", mcp, True)):
            with self.subTest(context=context):
                result = agent_browser.check_browser("firefox", context, None)
                self.assertTrue(result["healthy"])
                self.assertEqual(result["prerelease_dependency"], prerelease)
                self.assertEqual(self.execute.call_args.args[0][-2], str(module))
        (stable / "package.json").write_text(json.dumps({"name": "playwright", "version": "1.2.4-alpha"}))
        self.assertEqual(agent_browser.check_browser("firefox", "managed", None)["issue"], "runtime_version_mismatch")

    def test_unusable_node_prevents_payload_install_and_launch(self) -> None:
        self.managed_package(stable=True)
        with patch.object(agent_browser, "verify_service_node", side_effect=RuntimeError("untrusted Node")):
            result = agent_browser.check_browser("firefox", "managed", None, install=True)
        self.assertEqual(result["issue"], "node_unavailable")
        self.execute.assert_not_called()

    def test_failed_install_returns_failure_without_attempting_smoke(self) -> None:
        self.package(self.project, "1.57.2")
        self.execute.return_value = subprocess.CompletedProcess([], 1, "", "Missing libraries")
        result = agent_browser.check_browser("firefox", "project", str(self.project), install=True)
        self.assertFalse(result["ok"])
        self.assertEqual(result["issue"], "browser_install_failed")
        self.assertEqual(self.execute.call_count, 1)

    def test_missing_payload_is_actionable_and_not_automatically_installed(self) -> None:
        self.package(self.project, "1.57.2")
        self.execute.return_value = subprocess.CompletedProcess([], 1, "", "Executable doesn't exist at /cache/firefox")
        result = agent_browser.check_browser("firefox", "project", str(self.project))
        self.assertEqual(result["issue"], "browser_payload_missing")
        self.assertEqual(result["remediation"], "install_selected_browser_payload")
        self.assertFalse(result["rendering_verified"])
        self.assertEqual(self.execute.call_count, 1)

    def test_doctor_reports_missing_payload_and_native_firefox_together(self) -> None:
        self.package(self.project, "1.57.2")
        self.which.side_effect = lambda name: "/usr/bin/firefox-esr" if name == "firefox-esr" else None
        self.execute.side_effect = [
            subprocess.CompletedProcess([], 1, "", "Browser executable missing: /cache/firefox\n" + "x" * 2500),
            subprocess.CompletedProcess([], 0, "Mozilla Firefox 140.0esr", ""),
        ]
        args = argparse.Namespace(engine="firefox", context="project", project=str(self.project),
                                  browser_command="doctor", json=True)
        with redirect_stdout(output := StringIO()), patch.object(agent_browser, "is_cachyos", return_value=False):
            self.assertEqual(agent_browser.run_browser_command(args), 1)
        result = json.loads(output.getvalue())
        self.assertEqual(result["issue"], "browser_payload_missing")
        self.assertEqual(result["provisioning_argv"], [
            "basaltw", "agent", "browser", "install", "--engine", "firefox", "--context",
            "project", "--project", str(self.project), "--json",
        ])
        native = result["desktop"][0]
        self.assertEqual(native["browser_version"], "Mozilla Firefox 140.0esr")
        self.assertIsNone(native["launchable"])
        self.assertEqual(native["test_argv"], [
            "basaltw", "desktop", "develop", "browser", "--browser", "firefox-esr", "--project", str(self.project),
        ])
        self.assertEqual(self.execute.call_count, 2)

    def test_missing_runtime_does_not_fall_back_to_managed_or_global_modules(self) -> None:
        self.package(self.managed, "1.60.0")
        result = agent_browser.check_browser("firefox", "project", str(self.project), install=True)
        self.assertEqual(result["issue"], "runtime_missing")
        self.execute.assert_not_called()

    def test_pnpm_package_link_keeps_project_runtime(self) -> None:
        actual = self.package(self.root / "pnpm", "1.57.2")
        (self.project / "node_modules").mkdir()
        (self.project / "node_modules/playwright").symlink_to(actual)
        self.execute.return_value = self.smoke()
        result = agent_browser.check_browser("firefox", "project", str(self.project))
        self.assertTrue(result["ok"])
        self.assertEqual(self.execute.call_args.args[0][-2], str(actual))

    def test_wrong_engine_or_invalid_smoke_output_never_reports_healthy(self) -> None:
        self.package(self.project, "1.57.2")
        for response in (self.smoke("chromium"), subprocess.CompletedProcess([], 0, "not JSON", "")):
            with self.subTest(response=response.stdout):
                self.execute.return_value = response
                self.assertFalse(agent_browser.check_browser("firefox", "project", str(self.project))["healthy"])

    def test_timeout_and_os_failure_return_actionable_failure(self) -> None:
        self.package(self.project, "1.57.2")
        self.execute.side_effect = agent_browser.CommandTimeoutError("node", 180)
        result = agent_browser.check_browser("firefox", "project", str(self.project))
        self.assertEqual(result["issue"], "browser_timeout")
        self.execute.side_effect = OSError("Cannot launch Node")
        self.assertEqual(agent_browser.check_browser("firefox", "project", str(self.project))["issue"], "browser_check_failed")

    def test_command_dispatch_emits_json_and_nonzero_for_invalid_context_inputs(self) -> None:
        parser = argparse.ArgumentParser()
        agent_cli.add_agent_subparser(parser.add_subparsers(dest="command"))
        for arguments in (["--context", "project"], ["--context", "managed", "--project", str(self.project)]):
            args = parser.parse_args(["agent", "browser", "doctor", *arguments, "--json"])
            with redirect_stdout(output := StringIO()):
                self.assertEqual(agent_cli.run_agent_command(args), 2)
            result = json.loads(output.getvalue())
            self.assertEqual(result["issue"], "invalid_input")
            self.assertEqual(result["remediation"], "check_context_and_project_path")
        self.execute.assert_not_called()

    def test_readiness_retains_context_without_arbitrary_private_values(self) -> None:
        boot = self.root / "boot-id"
        boot.write_text("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee")
        for values, expected in (
            ({"engine": "chromium", "context": "managed", "network_origin": "host"},
             {"engine": "chromium", "context": "managed", "network_origin": "host"}),
            ({"engine": "chromium", "context": "managed-mcp", "network_origin": "host"},
             {"engine": "chromium", "context": "managed-mcp", "network_origin": "host"}),
            ({"engine": "/private/source", "context": "secret context", "network_origin": "https://private/"},
             {"engine": None, "context": None, "network_origin": None}),
            ({}, {"engine": None, "context": None, "network_origin": None}),
        ):
            with self.subTest(values=values):
                record = build_agent_readiness_record([], [{"capability": "browser", "healthy": True, **values}],
                                                       trigger="manual", boot_id_path=str(boot))
                context = record["capabilities"][0]
                self.assertEqual({key: context[key] for key in expected}, expected)

    def test_verbose_execution_preserves_json_stdout(self) -> None:
        self.package(self.project, "1.57.2")
        def verbose_run(*arguments, **kwargs):
            print("Running browser diagnostic")
            return self.smoke()
        self.execute.side_effect = verbose_run
        args = argparse.Namespace(engine="firefox", context="project", project=str(self.project), browser_command="doctor", json=True)
        with redirect_stdout(output := StringIO()), patch.object(agent_browser.sys, "stderr", StringIO()) as errors:
            self.assertEqual(agent_browser.run_browser_command(args), 0)
        self.assertTrue(json.loads(output.getvalue())["healthy"])
        self.assertIn("Running browser diagnostic", errors.getvalue())


class TestT3Preview(unittest.TestCase):
    def setUp(self) -> None:
        self.parser = argparse.ArgumentParser()
        agent_cli.add_agent_subparser(self.parser.add_subparsers(dest="command"))
        self.connect = self.enterContext(patch.object(t3_preview.socket, "create_connection"))
        self.tls = self.enterContext(patch.object(t3_preview.ssl, "create_default_context"))
        self.connection = self.enterContext(patch.object(t3_preview.http.client, "HTTPConnection"))
        self.response = self.connection.return_value.getresponse.return_value.__enter__.return_value
        self.response.status = 200
        self.response.getheaders.return_value = []

    def resolve(self, *extra: str) -> tuple[int, dict[str, object]]:
        args = self.parser.parse_args(["agent", "browser", "resolve-preview", "--port", "8080", "--json", *extra])
        with redirect_stdout(output := StringIO()):
            status = agent_cli.run_agent_command(args)
        return status, json.loads(output.getvalue())

    def test_default_target_preserves_t3_defaults(self) -> None:
        status, result = self.resolve()
        self.assertEqual(status, 0)
        self.assertEqual(result["navigation"], {"target": {"kind": "environment-port", "port": 8080}})
        self.connect.assert_called_once_with(("127.0.0.1", 8080), timeout=3)
        self.tls.assert_not_called()
        self.assertEqual(self.connection.return_value.request.call_args.args, ("GET", "/"))

    def test_https_probes_nested_route_with_localhost_identity(self) -> None:
        status, result = self.resolve("--host", "::1", "--protocol", "https", "--path", "/app/?tab=one#details")
        self.assertEqual(status, 0)
        self.assertEqual(result["upstream_url"], "https://[::1]:8080/app/?tab=one")
        self.assertEqual(result["navigation"], {"target": {
            "kind": "environment-port", "port": 8080, "protocol": "https", "path": "/app/?tab=one#details",
        }})
        self.connect.assert_called_once_with(("::1", 8080), timeout=3)
        self.tls.return_value.wrap_socket.assert_called_once_with(
            self.connect.return_value, server_hostname="localhost",
        )
        request = self.connection.return_value.request.call_args
        self.assertEqual(request.args, ("GET", "/app/?tab=one"))
        self.assertEqual(request.kwargs["headers"]["Host"], "localhost:8080")

    def test_default_falls_back_to_ipv6_after_ipv4_connect_failure(self) -> None:
        self.connect.side_effect = [ConnectionRefusedError("IPv4 refused"), self.connect.return_value]
        status, result = self.resolve("--path", "/app/")
        self.assertEqual(status, 0)
        self.assertEqual(result["upstream_url"], "http://[::1]:8080/app/")
        self.assertEqual(result["navigation"], {"target": {"kind": "environment-port", "port": 8080, "path": "/app/"}})
        self.assertEqual(self.connect.call_args_list, [
            call(("127.0.0.1", 8080), timeout=3), call(("::1", 8080), timeout=3),
        ])

    def test_explicit_host_does_not_fall_back(self) -> None:
        self.connect.side_effect = ConnectionRefusedError("refused")
        status, result = self.resolve("--host", "127.0.0.1")
        self.assertEqual(status, 1)
        self.assertEqual(result["issue"], "connection_refused")
        self.connect.assert_called_once_with(("127.0.0.1", 8080), timeout=3)

    def test_http_response_prevents_fallback(self) -> None:
        self.response.status = 404
        status, result = self.resolve()
        self.assertEqual(status, 1)
        self.assertEqual(result["issue"], "http_error")
        self.connect.assert_called_once_with(("127.0.0.1", 8080), timeout=3)

    def test_invalid_address_or_path_fails_before_network(self) -> None:
        for extra in (
            ("--host", "127.0.0.2"), ("--host", "192.0.2.1"), ("--port", "65536"),
            ("--path", "https://example.com/"), ("--path", "//example.com/"),
            ("--path", "/\\example.com/"), ("--path", "/app\r\nX-Test: value"),
        ):
            with self.subTest(extra=extra):
                self.assertEqual(self.resolve(*extra)[0], 2)
        self.connect.assert_not_called()

    def test_transport_failure_has_no_navigation(self) -> None:
        for protocol, probe, error, expected in (
            ("http", self.connect, ConnectionRefusedError("refused"), "connection_refused"),
            ("https", self.tls.return_value.wrap_socket, ssl.SSLCertVerificationError("untrusted"), "certificate_untrusted"),
        ):
            with self.subTest(issue=expected):
                probe.side_effect = error
                status, result = self.resolve("--protocol", protocol)
                probe.side_effect = None
                self.assertEqual(status, 1)
                self.assertEqual(result["issue"], expected)
                self.assertEqual(result["component"], "upstream")
                self.assertIsNone(result["navigation"])
                self.assertEqual(self.connect.call_count, 2 if protocol == "http" else 1)
                self.connect.reset_mock()

    def test_godot_checks_upstream_headers(self) -> None:
        self.assertEqual(self.resolve("--profile", "godot")[1]["issue"], "isolation_headers_missing")
        self.response.getheaders.return_value = [
            ("Cross-Origin-Opener-Policy", "same-origin"),
            ("Cross-Origin-Embedder-Policy", "require-corp"),
        ]
        self.assertEqual(self.resolve("--profile", "godot")[0], 0)


if __name__ == "__main__":
    unittest.main()

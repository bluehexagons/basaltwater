"""Tests for explicit agent browser automation provisioning."""

from __future__ import annotations

import argparse
from contextlib import redirect_stdout
from io import StringIO
import json
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from common import browser_automation_steps
from lib.agent import cli as agent_cli
from lib.arg_parser import add_setup_arguments
from lib.agent.skill_bundles import install_skill_bundle
from lib.config import SetupConfig
from lib.setup_rules.desktop import validate_browser_automation_settings
from plugins.common import extend_agent_steps
from plugins.common import get_custom_step_functions


def _config(*tools: str, browser_automation: str | None = "playwright") -> SetupConfig:
    return SetupConfig(
        host="example.test",
        username="agent",
        system_type="workstation_dev",
        agent_tools=list(tools),
        browser_automation=browser_automation,
    )


class BrowserAutomationConfigTests(unittest.TestCase):
    def test_parser_accepts_explicit_provider(self) -> None:
        parser = argparse.ArgumentParser()
        add_setup_arguments(parser, for_remote=True, include_host=False)

        args = parser.parse_args(
            ["--agent-tool", "codex", "--browser-automation", "playwright"]
        )

        self.assertEqual(args.agent_tools, ["codex"])
        self.assertEqual(args.browser_automation, "playwright")

    def test_config_serializes_provider_to_remote_and_saved_commands(self) -> None:
        config = _config("codex")

        self.assertIn("--browser-automation playwright", config.to_remote_args())
        self.assertIn("--browser-automation playwright", config.to_setup_command())
        self.assertEqual(config.to_dict()["browser_automation"], "playwright")

    def test_validation_requires_a_compatible_selected_agent(self) -> None:
        with self.assertRaisesRegex(ValueError, "codex or --agent-tool opencode"):
            validate_browser_automation_settings(_config("gh"))

        validate_browser_automation_settings(_config("codex", "opencode"))

    def test_browser_step_follows_payload_and_precedes_repositories(self) -> None:
        config = _config("codex")
        config.agent_payload = True
        config.agent_repos = ["https://github.com/example/project.git"]
        config.install_git_lfs = True
        steps: list[tuple[str, object]] = []

        extend_agent_steps(config, steps)  # type: ignore[arg-type]

        names = [name for name, _function in steps]
        self.assertLess(
            names.index("Copying agent tool configuration"),
            names.index("Installing agent browser automation"),
        )
        self.assertLess(
            names.index("Installing agent browser automation"),
            names.index("Installing Git LFS for agent repositories"),
        )
        self.assertLess(
            names.index("Installing Git LFS for agent repositories"),
            names.index("Cloning agent repositories on target"),
        )

    def test_browser_automation_is_available_to_explicit_custom_steps(self) -> None:
        self.assertIs(
            get_custom_step_functions()["install_browser_automation"],
            browser_automation_steps.install_browser_automation,
        )

    def test_agent_setup_reconciles_existing_browser_unless_disabled(self) -> None:
        config = _config("codex", browser_automation=None)
        steps: list[tuple[str, object]] = []

        extend_agent_steps(config, steps)  # type: ignore[arg-type]

        self.assertIn(
            (
                "Reconciling existing agent browser automation",
                browser_automation_steps.reconcile_existing_browser_automation,
            ),
            steps,
        )

        disabled = SetupConfig(
            host="example.test",
            username="agent",
            system_type="workstation_dev",
            agent_tools=["codex"],
            disable_browser_automation=True,
        )
        disabled_steps: list[tuple[str, object]] = []
        extend_agent_steps(disabled, disabled_steps)  # type: ignore[arg-type]
        self.assertNotIn(
            "Reconciling existing agent browser automation",
            [name for name, _function in disabled_steps],
        )


class BrowserAutomationProvisioningTests(unittest.TestCase):
    def test_headless_launchers_install_native_notification_policy(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with (
                patch.object(browser_automation_steps, "PLAYWRIGHT_MCP_WRAPPER", str(root / "mcp")),
                patch.object(browser_automation_steps, "PLAYWRIGHT_DOCTOR_WRAPPER", str(root / "doctor")),
                patch.object(browser_automation_steps, "PLAYWRIGHT_SMOKE_SCRIPT", str(root / "smoke.js")),
                patch.object(browser_automation_steps, "PLAYWRIGHT_MCP_CONFIG", str(root / "config.json")),
            ):
                browser_automation_steps._write_launchers()
            config = json.loads((root / "config.json").read_text())
            self.assertEqual(config["browser"]["launchOptions"]["args"], ["--disable-features=NativeNotifications"])
            self.assertEqual((root / "config.json").stat().st_mode & 0o777, 0o644)
            self.assertIn("--disable-features=NativeNotifications", (root / "smoke.js").read_text())
            self.assertIn('--config "$config_path"', (root / "mcp").read_text())
            self.assertEqual(json.loads((root / "mcp-firefox-config.json").read_text()), {"browser": {"browserName": "firefox"}})

    def test_existing_install_refreshes_both_runtimes_and_reconciles_launchers(self) -> None:
        config = _config("codex", browser_automation=None)
        with (
            patch.object(browser_automation_steps, "is_dry_run", return_value=False),
            patch.object(browser_automation_steps.os.path, "isfile", return_value=True),
            patch.object(browser_automation_steps, "install_service_node", return_value=True) as node,
            patch.object(browser_automation_steps, "_write_launchers") as write_launchers,
            patch.object(browser_automation_steps, "_install_runtime_package") as runtime,
        ):
            browser_automation_steps.reconcile_existing_browser_automation(config)

        node.assert_called_once_with()
        write_launchers.assert_called_once_with()
        self.assertEqual(runtime.call_args_list, [
            unittest.mock.call(config), unittest.mock.call(config, stable=True),
        ])

    def test_service_node_upgrade_failure_keeps_existing_launchers(self) -> None:
        config = _config("codex", browser_automation=None)
        with (
            patch.object(browser_automation_steps, "is_dry_run", return_value=False),
            patch.object(browser_automation_steps.os.path, "isfile", return_value=True),
            patch.object(browser_automation_steps, "install_service_node", side_effect=RuntimeError("Node verification failed")),
            patch.object(browser_automation_steps, "_write_launchers") as write_launchers,
        ):
            with self.assertRaisesRegex(RuntimeError, "Node verification failed"):
                browser_automation_steps.reconcile_existing_browser_automation(config)

        write_launchers.assert_not_called()

    def test_missing_existing_install_is_not_partially_recreated(self) -> None:
        config = _config("codex", browser_automation=None)
        with (
            patch.object(browser_automation_steps, "is_dry_run", return_value=False),
            patch.object(browser_automation_steps.os.path, "isfile", return_value=False),
            patch.object(browser_automation_steps, "_write_launchers") as write_launchers,
        ):
            browser_automation_steps.reconcile_existing_browser_automation(config)

        write_launchers.assert_not_called()

    def test_runtime_verification_covers_mcp_and_executed_dependencies(self) -> None:
        b = browser_automation_steps
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            versions = {"@playwright/mcp": "0.1.2", "playwright": "1.2.3-alpha", "playwright-core": "1.2.3-alpha"}
            integrity = "sha512-" + "A" * 86 + "=="
            expected = {name: (version, integrity) for name, version in versions.items()}
            inventory = {}
            for name, version in versions.items():
                module = root / "node_modules" / name
                module.mkdir(parents=True)
                data = {"name": name, "version": version}
                if name == "@playwright/mcp":
                    data["dependencies"] = {key: versions[key] for key in ("playwright", "playwright-core")}
                (module / "package.json").write_text(json.dumps(data))
                inventory[f"node_modules/{name}"] = {"version": version, "integrity": integrity}
            lock = root / "package-lock.json"
            lock.write_text(json.dumps({"packages": inventory}))
            self.assertEqual(b.verify_playwright_release(root, stable=False, expected=expected), "1.2.3-alpha")
            inventory["node_modules/playwright-core"]["integrity"] = "sha512-" + "B" * 86 + "=="
            lock.write_text(json.dumps({"packages": inventory}))
            with self.assertRaisesRegex(RuntimeError, "playwright-core"):
                b.verify_playwright_release(root, stable=False, expected=expected)

    def test_runtime_rejects_unsupported_node_before_installing_or_reusing_packages(self) -> None:
        for issue in ("unsupported Node", "untrusted path", "invalid version"):
            with self.subTest(issue=issue), tempfile.TemporaryDirectory() as directory, \
                    patch.object(browser_automation_steps, "PLAYWRIGHT_ROOT", directory), \
                    patch.object(browser_automation_steps, "verify_service_node", side_effect=RuntimeError(issue)), \
                    patch.object(browser_automation_steps, "run") as run, \
                    patch.object(browser_automation_steps, "_resolve_playwright_release") as resolve:
                with self.assertRaisesRegex(RuntimeError, issue):
                    browser_automation_steps._install_runtime_package(_config("codex"))
                resolve.assert_not_called()
                run.assert_not_called()

    def test_stable_channel_cannot_select_a_prerelease(self) -> None:
        b = browser_automation_steps
        with patch.object(b, "_npm_metadata", return_value={
            "name": "@playwright/test", "version": "1.2.3-alpha",
            "dependencies": {"playwright": "1.2.3-alpha"},
        }) as metadata:
            with self.assertRaisesRegex(RuntimeError, "exact runtime dependencies"):
                b._resolve_playwright_release(stable=True)
        metadata.assert_called_once_with("@playwright/test", "latest")

    def test_failed_candidate_smoke_keeps_current_release_until_retry_succeeds(self) -> None:
        b = browser_automation_steps
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "releases/0.1.1").mkdir(parents=True)
            (root / "current").symlink_to("releases/0.1.1")
            with (
                patch.object(b, "PLAYWRIGHT_ROOT", directory),
                patch.object(b, "verify_service_node"),
                patch.object(b, "_root_owned_path"),
                patch.object(b, "run") as run,
                patch.object(b, "_resolve_playwright_release", return_value={"@playwright/mcp": ("0.1.2", "integrity")}),
                patch.object(b, "verify_playwright_release", return_value="1.2.3"),
                patch.object(b, "_existing_firefox_payload", return_value=True),
                patch.object(b, "_install_browser") as browser,
                patch.object(b, "_run_smoke_test", side_effect=[None, RuntimeError("smoke failed"), None, None]) as smoke,
            ):
                config = _config("codex")
                with self.assertRaisesRegex(RuntimeError, "smoke failed"):
                    b._install_runtime_package(config)
                self.assertEqual((root / "current").readlink(), Path("releases/0.1.1"))
                self.assertFalse((root / "releases/0.1.2").exists())
                b._install_runtime_package(config)
                self.assertEqual((root / "current").readlink(), Path("releases/0.1.2"))
                self.assertEqual([call.kwargs.get("engine", "chromium") for call in browser.call_args_list],
                                 ["chromium", "firefox", "chromium", "firefox"])
                for call in browser.call_args_list:
                    self.assertEqual(call.kwargs["root"], root / "releases/0.1.2")
                for call in smoke.call_args_list:
                    self.assertEqual(call.kwargs["candidate"], root / "releases/0.1.2")
                run.reset_mock()
                smoke.reset_mock()
                b._install_runtime_package(config)
                self.assertFalse(any("install" in call.args[0][2:] for call in run.call_args_list))
                smoke.assert_not_called()

    def test_install_registers_only_selected_compatible_agents(self) -> None:
        config = _config("codex")
        targets = (
            "_install_runtime_package",
            "_write_launchers",
            "_install_browser",
            "reconcile_agent_workflow_skills",
            "_configure_codex",
            "_configure_opencode",
            "_run_smoke_test",
        )
        with (
            patch.object(browser_automation_steps, "is_dry_run", return_value=False),
            patch.object(
                browser_automation_steps,
                "missing_packages",
                return_value=["ca-certificates", "libstdc++6", "libatomic1"],
            ),
            patch.object(browser_automation_steps, "run") as packages,
            patch.object(browser_automation_steps, "install_service_node") as node,
            patch.object(browser_automation_steps, targets[0]) as runtime,
            patch.object(browser_automation_steps, targets[1]) as launchers,
            patch.object(browser_automation_steps, targets[2]) as browser,
            patch.object(browser_automation_steps, targets[3]) as skills,
            patch.object(browser_automation_steps, targets[4]) as codex,
            patch.object(browser_automation_steps, targets[5]) as opencode,
            patch.object(browser_automation_steps, targets[6]) as smoke,
        ):
            node.side_effect = lambda: self.assertIn("libstdc++6 libatomic1", packages.call_args.args[0])
            browser_automation_steps.install_browser_automation(config)

        node.assert_called_once_with()
        self.assertEqual(runtime.call_args_list, [unittest.mock.call(config), unittest.mock.call(config, stable=True)])
        launchers.assert_called_once_with()
        browser.assert_not_called()
        skills.assert_called_once_with(config)
        codex.assert_called_once_with(config)
        opencode.assert_not_called()
        smoke.assert_called_once_with(config)

    def test_installed_browser_packages_and_unchanged_launchers_skip_writes(self) -> None:
        config = _config("codex")
        with (
            patch.object(browser_automation_steps, "is_dry_run", return_value=False),
            patch.object(browser_automation_steps, "missing_packages", return_value=[]),
            patch.object(browser_automation_steps, "run") as packages,
            patch.object(browser_automation_steps, "install_service_node"),
            patch.object(browser_automation_steps, "_install_runtime_package"),
            patch.object(browser_automation_steps, "_write_launchers"),
            patch.object(browser_automation_steps, "reconcile_agent_workflow_skills"),
            patch.object(browser_automation_steps, "_configure_codex"),
            patch.object(browser_automation_steps, "_run_smoke_test"),
        ):
            browser_automation_steps.install_browser_automation(config)
        packages.assert_not_called()

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with patch.multiple(
                browser_automation_steps,
                PLAYWRIGHT_MCP_WRAPPER=str(root / "mcp"),
                PLAYWRIGHT_DOCTOR_WRAPPER=str(root / "doctor"),
                PLAYWRIGHT_SMOKE_SCRIPT=str(root / "smoke.js"),
                PLAYWRIGHT_MCP_CONFIG=str(root / "mcp-config.json"),
            ):
                browser_automation_steps._write_launchers()
                with patch.object(browser_automation_steps, "write_text_atomic") as write:
                    browser_automation_steps._write_launchers()
                write.assert_not_called()

    def test_browser_install_skips_only_with_marker_executable_and_registration(self) -> None:
        config = _config("codex")
        completed = SimpleNamespace(returncode=0, stdout="", stderr="")
        with (
            patch.object(browser_automation_steps, "get_user_home", return_value="/home/agent"),
            patch.object(browser_automation_steps.os.path, "exists", return_value=True),
            patch.object(
                browser_automation_steps,
                "_run_as_login_user",
                return_value=completed,
            ) as run_as_user,
        ):
            changed = browser_automation_steps._install_browser(config, root=Path("/fixture"), version="1.2.3")

        self.assertFalse(changed)
        run_as_user.assert_called_once()
        self.assertFalse(run_as_user.call_args.kwargs["login_shell"])
        probe = run_as_user.call_args.args[2]
        self.assertIn('test -f "$HOME/.cache/ms-playwright/.basaltwater-chromium-', probe)
        self.assertIn(f'browser_path="$({browser_automation_steps.SYSTEM_NODE} -e ', probe)
        self.assertEqual(probe.count(f'{browser_automation_steps.SYSTEM_NODE} -e '), 1)
        self.assertIn('test -f "$browser_path" && test -x "$browser_path"', probe)

    def test_browser_probe_rejects_missing_or_staged_cache_registration(self) -> None:
        b = browser_automation_steps
        with tempfile.TemporaryDirectory() as home:
            cache = Path(home, ".cache", "ms-playwright")
            (cache / ".links").mkdir(parents=True)
            (cache / ".basaltwater-chromium-1.2.3.installed").touch()
            # The native registry key for /fixture/node_modules/playwright-core.
            link = cache / ".links/b9ee657d741233981a01e597eed0c09657464cc1"
            with (patch.object(b, "get_user_home", return_value=home),
                  patch.object(b.os.path, "exists", return_value=True),
                  patch.object(b, "_browser_executable_command", return_value="printf /bin/sh"),
                  patch.object(b, "_run_as_login_user", return_value=SimpleNamespace(returncode=0)) as login):
                b._install_browser(_config("codex"), root=Path("/fixture"), version="1.2.3")
            probe = login.call_args.args[2]
            for value, valid in ((None, False), ("/old-stage/node_modules/playwright-core", False),
                                 ("/fixture/node_modules/playwright-core", True)):
                with self.subTest(value=value):
                    if value:
                        link.write_text(value)
                    result = subprocess.run(["/bin/sh", "-c", probe], env={"HOME": home}, timeout=5)
                    self.assertEqual(result.returncode == 0, valid)

    def test_browser_install_verifies_executable_before_recording_marker(self) -> None:
        config = _config("codex")
        missing_executable = SimpleNamespace(returncode=1, stdout="", stderr="")
        installed = SimpleNamespace(returncode=0, stdout="", stderr="")
        with (
            patch.object(browser_automation_steps, "get_user_home", return_value="/home/agent"),
            patch.object(browser_automation_steps.os.path, "exists", return_value=True),
            patch.object(
                browser_automation_steps,
                "_run_as_login_user",
                side_effect=[missing_executable, installed],
            ) as run_as_user,
        ):
            changed = browser_automation_steps._install_browser(config, root=Path("/fixture"), version="1.2.3")

        self.assertTrue(changed)
        self.assertEqual(run_as_user.call_count, 2)
        self.assertFalse(run_as_user.call_args_list[1].kwargs["login_shell"])
        install_command = run_as_user.call_args_list[1].args[2]
        self.assertIn(
            f'browser_path="$({browser_automation_steps.SYSTEM_NODE} -e ',
            install_command,
        )
        self.assertEqual(install_command.count(f'{browser_automation_steps.SYSTEM_NODE} -e '), 1)
        self.assertIn('test -f "$browser_path" && test -x "$browser_path"', install_command)
        self.assertIn("printf '%s\\n'", install_command)
        self.assertIn("PLAYWRIGHT_SKIP_BROWSER_GC=1", install_command)
        self.assertLess(install_command.index(" install chromium"), install_command.index("/usr/bin/cmp"))
        self.assertLess(install_command.index("/usr/bin/cmp"), install_command.index(".installed"))

    def test_resolve_playwright_release_caches_shared_dependencies_and_fetches_in_parallel(self) -> None:
        import time as time_module

        b = browser_automation_steps
        integrity = "sha512-" + "A" * 86 + "=="
        calls: list[tuple[str, str]] = []

        def fake_metadata(name: str, selector: str) -> dict:
            calls.append((name, selector))
            if name in {"playwright", "playwright-core"}:
                time_module.sleep(0.12)
                return {"name": name, "version": selector, "dist": {"integrity": integrity}}
            if name == "@playwright/mcp":
                return {
                    "name": name,
                    "version": "0.1.5",
                    "dependencies": {"playwright": "1.52.0", "playwright-core": "1.52.0"},
                    "dist": {"integrity": integrity},
                }
            return {
                "name": name,
                "version": "1.52.0",
                "dependencies": {"playwright": "1.52.0"},
                "dist": {"integrity": integrity},
            }

        t0 = time_module.monotonic()
        with patch.object(b, "_npm_metadata", side_effect=fake_metadata), b._npm_metadata_cache():
            mcp = b._resolve_playwright_release(stable=False)
            stable = b._resolve_playwright_release(stable=True)
        elapsed = time_module.monotonic() - t0

        self.assertEqual(mcp["playwright"], ("1.52.0", integrity))
        self.assertEqual(stable["playwright-core"], ("1.52.0", integrity))
        # playwright and playwright-core are fetched once (in parallel) and reused by stable=True.
        self.assertEqual(len(calls), 4)
        self.assertLess(elapsed, 0.22)

    def test_opencode_registration_merges_existing_configuration(self) -> None:
        config = _config("opencode")
        with tempfile.TemporaryDirectory() as temporary_directory:
            home = Path(temporary_directory)
            config_dir = home / ".config" / "opencode"
            config_dir.mkdir(parents=True)
            config_path = config_dir / "opencode.json"
            config_path.write_text(
                json.dumps({"theme": "system", "mcp": {"existing": {"enabled": True}}}),
                encoding="utf-8",
            )
            with (
                patch.object(browser_automation_steps, "_tool_available", return_value=True),
                patch.object(browser_automation_steps, "get_user_home", return_value=str(home)),
                patch.object(browser_automation_steps, "_chown_user_directory_chain"),
                patch.object(browser_automation_steps.pwd, "getpwnam", return_value=SimpleNamespace(
                    pw_uid=os.getuid(), pw_gid=os.getgid())),
            ):
                browser_automation_steps._configure_opencode(config)

            value = json.loads(config_path.read_text(encoding="utf-8"))
            self.assertEqual(value["theme"], "system")
            self.assertTrue(value["mcp"]["existing"]["enabled"])
            self.assertEqual(
                value["mcp"][browser_automation_steps.PLAYWRIGHT_MCP_SERVER_NAME],
                {
                    "type": "local",
                    "command": [browser_automation_steps.PLAYWRIGHT_MCP_WRAPPER],
                    "enabled": True,
                    "timeout": 30000,
                },
            )
            self.assertEqual(config_path.stat().st_mode & 0o777, 0o600)

    def test_codex_registration_reconciles_managed_server(self) -> None:
        config = _config("codex")
        successful = SimpleNamespace(returncode=0, stdout="", stderr="")
        with (
            patch.object(browser_automation_steps, "_tool_path", return_value="/opt/agent tools/codex"),
            patch.object(browser_automation_steps, "get_user_home", return_value="/home/agent"),
            patch.object(
                browser_automation_steps,
                "_run_as_login_user",
                return_value=successful,
            ) as run_as_user,
        ):
            browser_automation_steps._configure_codex(config)

        run_as_user.assert_called_once()
        self.assertEqual(
            run_as_user.call_args.args[2],
            "CODEX_HOME=/home/agent/.codex '/opt/agent tools/codex' mcp add basaltwater-playwright -- "
            + browser_automation_steps.PLAYWRIGHT_MCP_WRAPPER,
        )

    def test_codex_registration_reports_add_failure(self) -> None:
        config = _config("codex")
        failed = SimpleNamespace(
            returncode=1,
            stdout="",
            stderr="private-fixture",
        )
        with (
            patch.object(browser_automation_steps, "_tool_path", return_value="/usr/bin/codex"),
            patch.object(browser_automation_steps, "get_user_home", return_value="/home/agent"),
            patch.object(
                browser_automation_steps,
                "_run_as_login_user",
                return_value=failed,
            ),
        ):
            with self.assertRaisesRegex(RuntimeError, "could not update MCP") as error:
                browser_automation_steps._configure_codex(config)
            self.assertNotIn("private-fixture", str(error.exception))

    def test_opencode_jsonc_registration_accepts_comments_and_preserves_values(self) -> None:
        config = _config("opencode")
        with tempfile.TemporaryDirectory() as temporary_directory:
            home = Path(temporary_directory)
            config_dir = home / ".config" / "opencode"
            config_dir.mkdir(parents=True)
            config_path = config_dir / "opencode.jsonc"
            config_path.write_text(
                "{\n"
                "  // Keep this JSONC file supported.\n"
                "  \"theme\": \"https://example.test//path\",\n"
                "  \"mcp\": {\n"
                "    \"existing\": {\"enabled\": true,},\n"
                "  },\n"
                "}\n",
                encoding="utf-8",
            )
            with (
                patch.object(browser_automation_steps, "_tool_available", return_value=True),
                patch.object(browser_automation_steps, "get_user_home", return_value=str(home)),
                patch.object(browser_automation_steps, "_chown_user_directory_chain"),
                patch.object(browser_automation_steps.pwd, "getpwnam", return_value=SimpleNamespace(
                    pw_uid=os.getuid(), pw_gid=os.getgid())),
            ):
                browser_automation_steps._configure_opencode(config)

            value = browser_automation_steps._load_opencode_config(str(config_path))
            self.assertEqual(value["theme"], "https://example.test//path")
            self.assertTrue(value["mcp"]["existing"]["enabled"])
            self.assertEqual(
                value["mcp"][browser_automation_steps.PLAYWRIGHT_MCP_SERVER_NAME]["timeout"],
                30000,
            )

    def test_jsonc_registration_preserves_malformed_config_without_writing(self) -> None:
        config = _config("opencode")
        for content in ('{"value":1/*comment*/2}', '{"value":tru/*comment*/e}', '{"mcp":{}} /* unclosed'):
            with self.subTest(content=content), tempfile.TemporaryDirectory() as directory:
                home = Path(directory)
                config_dir = home / '.config' / 'opencode'
                config_dir.mkdir(parents=True)
                path = config_dir / 'opencode.jsonc'
                path.write_text(content, encoding='utf-8')
                with (
                    patch.object(browser_automation_steps, '_tool_available', return_value=True),
                    patch.object(browser_automation_steps, 'get_user_home', return_value=str(home)),
                    patch.object(browser_automation_steps, 'write_json_atomic') as write,
                    patch.object(browser_automation_steps, '_chown_user_directory_chain') as chown,
                ):
                    with self.assertRaisesRegex(RuntimeError, 'malformed'):
                        browser_automation_steps._configure_opencode(config)
                    write.assert_not_called()
                    chown.assert_not_called()
                self.assertEqual(path.read_text(encoding='utf-8'), content)

    def test_jsonc_block_comments_preserve_valid_values(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'opencode.jsonc'
            path.write_text('{/* block */"text":"/* literal */", "value":/* before */12,}', encoding='utf-8')
            self.assertEqual(browser_automation_steps._load_opencode_config(str(path)), {'text': '/* literal */', 'value': 12})

    def test_opencode_registration_rejects_linked_and_special_files(self) -> None:
        for filename in ("opencode.json", "opencode.jsonc"):
            for kind in ("symlink", "hardlink", "fifo"):
                with self.subTest(filename=filename, kind=kind), tempfile.TemporaryDirectory() as directory:
                    home = Path(directory)
                    config_dir = home / ".config" / "opencode"
                    config_dir.mkdir(parents=True)
                    path = config_dir / filename
                    outside = home / "private.json"
                    original = '{"private": "must not be copied"}'
                    outside.write_text(original, encoding="utf-8")
                    # Make the later content verification advance atime on relatime mounts.
                    os.utime(outside, ns=(0, outside.stat().st_mtime_ns))
                    if kind == "symlink":
                        path.symlink_to(outside)
                    elif kind == "hardlink":
                        os.link(outside, path)
                    else:
                        os.mkfifo(path)
                    original_stat = path.lstat()
                    with (
                        patch.object(browser_automation_steps, "_tool_available", return_value=True),
                        patch.object(browser_automation_steps, "get_user_home", return_value=str(home)),
                        patch.object(browser_automation_steps, "write_json_atomic") as write,
                        patch.object(browser_automation_steps, "_chown_user_directory_chain") as chown,
                    ):
                        with self.assertRaisesRegex(RuntimeError, "Cannot update"):
                            browser_automation_steps._configure_opencode(_config("opencode"))
                        write.assert_not_called()
                        chown.assert_not_called()
                    self.assertFalse(agent_cli._opencode_browser_registration(str(home)))
                    # Verify metadata before our own read updates the hard-linked inode's atime.
                    self.assertEqual(path.lstat(), original_stat)
                    self.assertEqual(outside.read_text(encoding="utf-8"), original)

    def test_codex_registration_does_not_match_command_in_another_section(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            home = Path(temporary_directory)
            codex_dir = home / ".codex"
            codex_dir.mkdir()
            (codex_dir / "config.toml").write_text(
                f"[mcp_servers.{browser_automation_steps.PLAYWRIGHT_MCP_SERVER_NAME}]\n"
                "enabled = true\n"
                "[mcp_servers.other]\n"
                f'command = "{agent_cli._BROWSER_MCP_WRAPPER}"\n',
                encoding="utf-8",
            )

            self.assertFalse(agent_cli._codex_browser_registration(str(home)))

    def test_managed_mcp_launcher_is_headless_and_isolated(self) -> None:
        content = browser_automation_steps._MCP_WRAPPER_CONTENT

        self.assertIn("--headless", content)
        self.assertIn("--isolated", content)
        self.assertIn("engine.executablePath()", content)
        self.assertIn('"$release/node_modules/playwright" "$engine"', content)
        self.assertIn(
            'if [ ! -f "$browser_path" ] || [ ! -x "$browser_path" ]; then',
            content,
        )
        self.assertIn('--executable-path "$browser_path"', content)
        self.assertIn("--caps vision", content)
        self.assertIn('umask 077', content)
        self.assertIn(
            'output_dir="$HOME/.local/state/basaltwater/playwright-mcp"',
            content,
        )
        self.assertIn('--output-dir "$output_dir"', content)
        self.assertIn(
            f"--output-max-size {browser_automation_steps.PLAYWRIGHT_MCP_OUTPUT_MAX_BYTES}",
            content,
        )
        self.assertIn(
            f"--timeout-settle {browser_automation_steps.PLAYWRIGHT_MCP_SETTLE_TIMEOUT_MS}",
            content,
        )
        self.assertNotIn("--no-sandbox", content)
        self.assertIn('PLAYWRIGHT_BROWSERS_PATH="$HOME/.cache/ms-playwright"', content)

    def test_smoke_test_has_slow_target_budget_and_hard_process_limit(self) -> None:
        self.assertIn(
            f"timeout: {browser_automation_steps.PLAYWRIGHT_SMOKE_ACTION_TIMEOUT_MS}",
            browser_automation_steps._SMOKE_SCRIPT_CONTENT,
        )
        self.assertIn(
            "setDefaultNavigationTimeout",
            browser_automation_steps._SMOKE_SCRIPT_CONTENT,
        )
        self.assertIn(
            "viewport: { width: 640, height: 480 }",
            browser_automation_steps._SMOKE_SCRIPT_CONTENT,
        )
        self.assertIn(
            f"{browser_automation_steps.PLAYWRIGHT_SMOKE_PROCESS_TIMEOUT_SECONDS}s",
            browser_automation_steps._DOCTOR_WRAPPER_CONTENT,
        )

    def test_wrapper_selects_engine_and_private_output_without_starting_browser(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runtime = root / "runtime"
            release = runtime / "release"
            release.mkdir(parents=True)
            current = runtime / "current"
            current.symlink_to(release, target_is_directory=True)
            browser = root / "browser"
            browser.touch(mode=0o700)
            node = root / "node"
            node.write_text('#!/bin/sh\n[ -z "${NODE_OPTIONS+x}${NODE_PATH+x}" ] || exit 99\n'
                            '[ "$NODE_EXTRA_CA_CERTS" = "/fixture/ca.pem" ] || exit 98\n'
                            'if [ "$1" = "-e" ]; then\n'
                            f'  echo "{browser}"\nelse\n  printf "%s\\n" "$@"\nfi\n')
            node.chmod(0o700)
            wrapper = root / "mcp"
            wrapper.write_text(
                browser_automation_steps._MCP_WRAPPER_CONTENT
                .replace(browser_automation_steps.PLAYWRIGHT_ROOT, str(runtime))
                .replace(browser_automation_steps.SYSTEM_NODE, str(node))
            )
            for engine, arguments, suffix in (("chromium", [], ""), ("firefox", ["--engine", "firefox"], "/firefox")):
                result = subprocess.run(["sh", str(wrapper), *arguments], env={"HOME": directory,
                                        "NODE_OPTIONS": "--require=/unrelated/preload", "NODE_PATH": "/unrelated/modules",
                                        "NODE_EXTRA_CA_CERTS": "/fixture/ca.pem"},
                                        text=True, capture_output=True, timeout=5, check=False)
                self.assertEqual(result.returncode, 0, result.stderr)
                argv = result.stdout.splitlines()
                self.assertEqual(argv[0], str(release / "node_modules/@playwright/mcp/cli.js"))
                self.assertEqual(argv[argv.index("--browser") + 1], engine)
                evidence = root / (".local/state/basaltwater/playwright-mcp" + suffix)
                self.assertEqual(argv[argv.index("--output-dir") + 1], str(evidence))
                self.assertEqual(evidence.stat().st_mode & 0o777, 0o700)
            doctor = root / "doctor"
            doctor.write_text(browser_automation_steps._DOCTOR_WRAPPER_CONTENT.replace(browser_automation_steps.SYSTEM_NODE, str(node)))
            result = subprocess.run(["sh", str(doctor)], env={"HOME": directory, "NODE_OPTIONS": "--invalid",
                                    "NODE_PATH": "/unrelated/modules", "NODE_EXTRA_CA_CERTS": "/fixture/ca.pem"},
                                    text=True, capture_output=True, timeout=5, check=False)
            self.assertEqual(result.returncode, 0, result.stderr)
            current.unlink()
            result = subprocess.run(["sh", str(wrapper)], env={"HOME": directory},
                                    text=True, capture_output=True, timeout=5, check=False)
            self.assertEqual(result.returncode, 1)
            self.assertIn("Managed Playwright runtime is missing", result.stderr)
            for args in (["--engine"], ["--engine", "invalid"]):
                result = subprocess.run(["sh", str(wrapper), *args], env={"HOME": directory},
                                        capture_output=True, timeout=5, check=False)
                self.assertEqual(result.returncode, 2)

    def test_smoke_test_reports_resource_pressure_on_process_timeout(self) -> None:
        config = _config("opencode")
        timed_out = SimpleNamespace(returncode=124, stdout="", stderr="")
        with (
            patch.object(browser_automation_steps, "get_user_home", return_value="/home/agent"),
            patch.object(
                browser_automation_steps,
                "_run_as_login_user",
                return_value=timed_out,
            ) as run_as_user,
        ):
            with self.assertRaisesRegex(RuntimeError, "memory, swap, or storage pressure"):
                browser_automation_steps._run_smoke_test(config)

        self.assertFalse(run_as_user.call_args.kwargs["check"])


class BrowserAutomationDoctorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.enterContext(patch("lib.service_node.verify_service_node"))

    def test_agent_doctor_only_runs_smoke_with_verified_launchers(self) -> None:
        completed = SimpleNamespace(returncode=0, stdout="browser-ready\n", stderr="")
        with (
            patch.object(agent_cli.os.path, "isfile", return_value=True) as isfile,
            patch.object(agent_cli.os, "access", return_value=True),
            patch.object(agent_cli, "_browser_launchers_secure") as security,
            patch.object(
                agent_cli,
                "_browser_running_processes",
                return_value={"total": 0, "stale": 0, "inspected": True},
            ),
            patch.object(
                agent_cli,
                "_browser_workflow_skills",
                return_value=("basaltwater-playwright-testing",),
            ),
            patch.object(
                agent_cli,
                "_browser_launcher_features",
                return_value={
                    "browser_selection": True,
                    "private_evidence": True,
                    "bounded_evidence": True,
                    "coordinate_input": True,
                    "webgl_settle_delay": True,
                    "service_node": True,
                },
            ),
            patch.object(
                agent_cli,
                "_tool_path",
                side_effect=lambda tool, _home: "/tmp/codex" if tool == "codex" else None,
            ),
            patch.object(agent_cli, "_codex_browser_registration", return_value=True),
            patch.object(agent_cli.subprocess, "run", return_value=completed) as run,
        ):
            for secure, installed, issue, remediation in (
                (True, True, None, None),
                (None, True, "launchers_unverified", "verify_launchers_from_host"),
                (None, False, "launchers_unverified", "verify_launchers_from_host"),
                (False, True, "launchers_unsafe", "inspect_launcher_security_then_rerun_saved_setup"),
            ):
                with self.subTest(secure=secure, installed=installed):
                    security.return_value = secure
                    isfile.return_value = installed
                    run.reset_mock()
                    result = agent_cli.inspect_browser_automation("/home/agent")
                    self.assertIs(result["launchers_secure"], secure)
                    self.assertIs(result["healthy"], secure is True)
                    self.assertEqual(result["issues"], [issue] if issue else [])
                    self.assertEqual(result["remediation"], remediation)
                    if secure is True:
                        self.assertTrue(result["smoke_test"])
                        self.assertGreater(
                            run.call_args.kwargs["timeout"],
                            browser_automation_steps.PLAYWRIGHT_SMOKE_PROCESS_TIMEOUT_SECONDS,
                        )
                    else:
                        run.assert_not_called()
                        self.assertIsNone(result["smoke_test"])
                        self.assertIsNone(result["launchable"])

                    if secure is None:
                        args = argparse.Namespace(
                            agent_command="doctor", agent_doctor_capabilities=["browser"],
                            agent_doctor_tools=None, json=False,
                        )
                        with patch.object(agent_cli, "inspect_browser_automation", return_value=result), \
                                patch.object(agent_cli, "inspect_agent_tools", return_value=[]), \
                                redirect_stdout(output := StringIO()):
                            self.assertEqual(agent_cli.run_agent_command(args), 1)
                        self.assertIn("launcher security is unverified", output.getvalue())
                        self.assertIn("smoke test was skipped", output.getvalue())
                        self.assertNotIn("unsafe ownership", output.getvalue())
                        self.assertNotIn("launchers are not installed", output.getvalue())

    def test_agent_doctor_requires_stale_sessions_to_restart(self) -> None:
        completed = SimpleNamespace(returncode=0, stdout="browser-ready\n", stderr="")
        with (
            patch.object(agent_cli.os.path, "isfile", return_value=True),
            patch.object(agent_cli.os, "access", return_value=True),
            patch.object(agent_cli, "_browser_launchers_secure", return_value=True),
            patch.object(
                agent_cli,
                "_browser_launcher_features",
                return_value={
                    "browser_selection": True,
                    "private_evidence": True,
                    "bounded_evidence": True,
                    "coordinate_input": True,
                    "webgl_settle_delay": True,
                    "service_node": True,
                },
            ),
            patch.object(
                agent_cli,
                "_browser_running_processes",
                return_value={"total": 2, "stale": 1, "inspected": True},
            ),
            patch.object(
                agent_cli,
                "_browser_workflow_skills",
                return_value=("basaltwater-playwright-testing",),
            ),
            patch.object(
                agent_cli,
                "_tool_path",
                side_effect=lambda tool, _home: "/tmp/codex" if tool == "codex" else None,
            ),
            patch.object(agent_cli, "_codex_browser_registration", return_value=True),
            patch.object(agent_cli.subprocess, "run", return_value=completed),
        ):
            result = agent_cli.inspect_browser_automation("/home/agent")

        self.assertFalse(result["healthy"])
        self.assertEqual(result["issues"], ["stale_processes"])
        self.assertEqual(result["remediation"], "restart_agent_sessions")

    def test_doctor_checks_registration_and_local_browser_smoke_test(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            home = root / "home"
            home.mkdir()
            mcp_wrapper = root / "playwright-mcp"
            doctor_wrapper = root / "playwright-doctor"
            mcp_wrapper.write_text(
                "#!/bin/sh\n"
                "umask 077\n"
                "unset NODE_OPTIONS NODE_PATH\n"
                'output_dir="$HOME/.local/state/basaltwater/playwright-mcp"\n'
                'browser_path="$(printf \'%s\' '
                '"$HOME/.cache/ms-playwright/chromium/chrome")" '
                "# chromium.executablePath()\n"
                f"exec {browser_automation_steps.SYSTEM_NODE} {agent_cli._BROWSER_MCP_CLI} --caps vision "
                '--executable-path "$browser_path" '
                '--output-dir "$output_dir" --timeout-settle 1000 '
                f"--output-max-size {agent_cli._BROWSER_OUTPUT_MAX_BYTES}\n",
                encoding="utf-8",
            )
            doctor_wrapper.write_text(browser_automation_steps._DOCTOR_WRAPPER_CONTENT, encoding="utf-8")
            os.chmod(mcp_wrapper, 0o755)
            os.chmod(doctor_wrapper, 0o755)
            codex_dir = home / ".codex"
            codex_dir.mkdir()
            (codex_dir / "config.toml").write_text(
                f"[mcp_servers.{browser_automation_steps.PLAYWRIGHT_MCP_SERVER_NAME}]\n"
                f'command = "{mcp_wrapper}"\n',
                encoding="utf-8",
            )
            skill_dir = (
                home
                / ".agents"
                / "skills"
                / "basaltwater-playwright-testing"
            )
            skill_dir.parent.mkdir(parents=True)
            source = Path(__file__).resolve().parents[1] / "common/agent_skills/basaltwater-playwright-testing"
            install_skill_bundle(source, skill_dir, os.getuid(), os.getgid())

            def tool_path(tool: str, _home: str) -> str | None:
                return "/tmp/codex" if tool == "codex" else None

            with (
                patch.object(agent_cli, "_BROWSER_MCP_WRAPPER", str(mcp_wrapper)),
                patch.object(agent_cli, "_BROWSER_DOCTOR_WRAPPER", str(doctor_wrapper)),
                patch.object(agent_cli, "_browser_launchers_secure", return_value=True),
                patch.object(agent_cli.subprocess, "run", return_value=SimpleNamespace(
                    returncode=0, stdout="browser-ready\n", stderr="")),
                patch.object(
                    agent_cli,
                    "_browser_running_processes",
                    return_value={"total": 0, "stale": 0, "inspected": True},
                ),
                patch.object(agent_cli, "_tool_path", side_effect=tool_path),
            ):
                result = agent_cli.inspect_browser_automation(str(home))

        self.assertTrue(result["installed"])
        self.assertTrue(result["launchers_secure"])
        self.assertTrue(result["smoke_test"])
        self.assertTrue(result["managed_defaults"])
        self.assertEqual(result["registrations"], {"codex": True})
        self.assertEqual(
            result["workflow_skills"],
            ["basaltwater-playwright-testing"],
        )
        self.assertTrue(result["workflow_skill_ready"])
        self.assertTrue(result["healthy"])

    def test_doctor_explains_missing_mcp_browser_selection(self) -> None:
        completed = SimpleNamespace(returncode=0, stdout="browser-ready\n", stderr="")
        with (
            patch.object(agent_cli.os.path, "isfile", return_value=True),
            patch.object(agent_cli.os, "access", return_value=True),
            patch.object(agent_cli, "_browser_launchers_secure", return_value=True),
            patch.object(
                agent_cli,
                "_browser_running_processes",
                return_value={"total": 0, "stale": 0, "inspected": True},
            ),
            patch.object(
                agent_cli,
                "_browser_workflow_skills",
                return_value=("basaltwater-playwright-testing",),
            ),
            patch.object(
                agent_cli,
                "_browser_launcher_features",
                return_value={
                    "browser_selection": False,
                    "private_evidence": True,
                    "bounded_evidence": True,
                    "coordinate_input": True,
                    "webgl_settle_delay": True,
                    "service_node": True,
                },
            ),
            patch.object(
                agent_cli,
                "_tool_path",
                side_effect=lambda tool, _home: "/tmp/codex" if tool == "codex" else None,
            ),
            patch.object(agent_cli, "_codex_browser_registration", return_value=True),
            patch.object(agent_cli.subprocess, "run", return_value=completed),
        ):
            result = agent_cli.inspect_browser_automation("/home/agent")

        self.assertFalse(result["healthy"])
        self.assertEqual(result["issues"], ["mcp_browser_selection_missing"])
        self.assertEqual(result["remediation"], "rerun_saved_setup")

    def test_doctor_rejects_missing_or_incompatible_workflow_skill(self) -> None:
        with (
            patch.object(agent_cli.os.path, "isfile", return_value=True),
            patch.object(agent_cli.os, "access", return_value=True),
            patch.object(agent_cli, "_browser_launchers_secure", return_value=True),
            patch.object(
                agent_cli,
                "_browser_running_processes",
                return_value={"total": 0, "stale": 0, "inspected": True},
            ),
            patch.object(
                agent_cli,
                "_browser_workflow_skills",
                side_effect=(
                    (),
                    ("basaltwater-t3-preview-testing",),
                    (
                        "basaltwater-browser-testing",
                        "basaltwater-playwright-testing",
                    ),
                ),
            ),
            patch.object(
                agent_cli,
                "_browser_launcher_features",
                return_value={
                    "browser_selection": True,
                    "private_evidence": True,
                    "bounded_evidence": True,
                    "coordinate_input": True,
                    "webgl_settle_delay": True,
                    "service_node": True,
                },
            ),
            patch.object(
                agent_cli,
                "_tool_path",
                side_effect=lambda tool, _home: (
                    "/tmp/codex" if tool == "codex" else None
                ),
            ),
            patch.object(agent_cli, "_codex_browser_registration", return_value=True),
        ):
            for expected_skills in (
                [],
                ["basaltwater-t3-preview-testing"],
                [
                    "basaltwater-browser-testing",
                    "basaltwater-playwright-testing",
                ],
            ):
                with self.subTest(workflow_skills=expected_skills):
                    result = agent_cli.inspect_browser_automation(
                        "/home/agent",
                        run_smoke=False,
                    )
                    self.assertFalse(result["configured"])
                    self.assertFalse(result["workflow_skill_ready"])
                    self.assertEqual(result["workflow_skills"], expected_skills)
                    self.assertEqual(
                        result["issues"],
                        ["workflow_skill_missing_or_stale"],
                    )
                    self.assertEqual(
                        result["remediation"],
                        "rerun_saved_setup",
                    )

    def test_doctor_detects_active_processes_with_stale_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            home = root / "home"
            proc = root / "proc"
            home.mkdir()
            proc.mkdir()
            current = proc / "100"
            stale = proc / "200"
            current.mkdir()
            stale.mkdir()
            output_dir = home / ".local" / "state" / "basaltwater" / "playwright-mcp"
            browser_path = (
                home
                / ".cache"
                / "ms-playwright"
                / "chromium-1237"
                / "chrome-linux64"
                / "chrome"
            )
            browser_path.parent.mkdir(parents=True)
            browser_path.write_text("browser", encoding="utf-8")
            os.chmod(browser_path, 0o755)
            current_arguments = [
                browser_automation_steps.SYSTEM_NODE,
                agent_cli._BROWSER_MCP_CLI,
                "--headless",
                "--isolated",
                "--executable-path",
                str(browser_path),
                "--caps",
                "vision",
                "--output-dir",
                str(output_dir),
                "--timeout-settle",
                "1000",
                "--output-max-size",
                str(agent_cli._BROWSER_OUTPUT_MAX_BYTES),
            ]
            (current / "cmdline").write_bytes(
                b"\0".join(argument.encode() for argument in current_arguments) + b"\0"
            )
            firefox = proc / "300"
            firefox.mkdir()
            firefox_arguments = [*current_arguments, "--browser", "firefox"]
            firefox_arguments[firefox_arguments.index("--output-dir") + 1] = str(output_dir / "firefox")
            (firefox / "cmdline").write_bytes(b"\0".join(argument.encode() for argument in firefox_arguments) + b"\0")
            (stale / "cmdline").write_bytes(
                b"\0".join(
                    argument.encode()
                    for argument in (
                        "/usr/bin/node",
                        agent_cli._BROWSER_MCP_CLI,
                        "--headless",
                        "--isolated",
                    )
                )
                + b"\0"
            )

            obsolete = proc / "400"
            obsolete.mkdir()
            obsolete_arguments = ["/usr/bin/node", *current_arguments[1:]]
            (obsolete / "cmdline").write_bytes(b"\0".join(argument.encode() for argument in obsolete_arguments) + b"\0")

            result = agent_cli._browser_running_processes(str(home), str(proc))

        self.assertEqual(
            result,
            {"total": 4, "stale": 2, "inspected": True},
        )

    def test_doctor_rejects_stale_launcher_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            wrapper = Path(temporary_directory) / "playwright-mcp"
            wrapper.write_text(
                "#!/bin/sh\nexec playwright-mcp --headless\n",
                encoding="utf-8",
            )

            features = agent_cli._browser_launcher_features(str(wrapper))

        self.assertEqual(
            features,
            {
                "browser_selection": False,
                "private_evidence": False,
                "bounded_evidence": False,
                "coordinate_input": False,
                "webgl_settle_delay": False,
                "service_node": False,
            },
        )

    def test_launcher_security_distinguishes_unmapped_and_unsafe_owners(self) -> None:
        secure = SimpleNamespace(st_mode=stat.S_IFREG | 0o755, st_uid=0)
        writable = SimpleNamespace(st_mode=stat.S_IFREG | 0o775, st_uid=0)
        user_owned = SimpleNamespace(st_mode=stat.S_IFREG | 0o755, st_uid=1000)
        nobody = SimpleNamespace(st_mode=stat.S_IFREG | 0o755, st_uid=65534)
        symlink = SimpleNamespace(st_mode=stat.S_IFLNK | 0o777, st_uid=0)
        with tempfile.TemporaryDirectory() as directory:
            uid_map = Path(directory) / "uid_map"
            overflow = Path(directory) / "overflowuid"
            for mapping, overflow_uid, metadata, expected in (
                ("0 0 4294967295\n", 65534, secure, True),
                ("0 0 4294967295\n", 65534, writable, False),
                ("0 0 4294967295\n", 65534, user_owned, False),
                ("0 0 4294967295\n", 65534, nobody, False),
                ("0 0 4294967295\n", 65534, symlink, False),
                ("1000 1000 1\n", 65534, nobody, None),
                ("1000 1000 1\n65534 65534 1\n", 65534, nobody, None),
                ("1000 1000 1\n", 65534, user_owned, False),
                ("0 1000 1\n", 65534, secure, False),
                ("0 0 1\n", 65534, nobody, False),
                ("1000 1000 1\n", 1000, user_owned, None),
                ("invalid\n", 65534, secure, None),
                ("", 65534, nobody, None),
                ("0 0 0\n", 65534, secure, None),
                ("0 -1 1\n", 65534, secure, None),
                ("0 0 4294967295\n", -1, secure, None),
                ("invalid\n", 65534, writable, False),
            ):
                with self.subTest(mapping=mapping, owner=metadata.st_uid, expected=expected):
                    uid_map.write_text(mapping, encoding="ascii")
                    overflow.write_text(str(overflow_uid), encoding="ascii")
                    with patch.object(agent_cli.os, "lstat", return_value=metadata):
                        self.assertIs(agent_cli._browser_launchers_secure(
                            ("one", "two"), uid_map_path=str(uid_map), overflow_uid_path=str(overflow),
                        ), expected)

            uid_map.write_text("1000 1000 1\n", encoding="ascii")
            overflow.write_text("65534", encoding="ascii")
            for metadata, expected in (
                ([PermissionError(), nobody], None),
                ([FileNotFoundError()], False),
                ([nobody, writable], False),
                ([nobody, symlink], False),
            ):
                with self.subTest(metadata=metadata), patch.object(agent_cli.os, "lstat", side_effect=metadata):
                    self.assertIs(agent_cli._browser_launchers_secure(
                        ("one", "two"), uid_map_path=str(uid_map), overflow_uid_path=str(overflow),
                    ), expected)
            uid_map.unlink()
            with patch.object(agent_cli.os, "lstat", return_value=secure):
                self.assertIsNone(agent_cli._browser_launchers_secure(
                    ("one",), uid_map_path=str(uid_map), overflow_uid_path=str(overflow),
                ))

    def test_doctor_accepts_opencode_jsonc_registration(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            home = Path(temporary_directory)
            config_dir = home / ".config" / "opencode"
            config_dir.mkdir(parents=True)
            (config_dir / "opencode.jsonc").write_text(
                f'{{"mcp": {{"{browser_automation_steps.PLAYWRIGHT_MCP_SERVER_NAME}": {{'
                "\"type\": \"local\", "
                f"\"command\": [\"{agent_cli._BROWSER_MCP_WRAPPER}\"], "
                "\"enabled\": true, \"timeout\": 30000,"
                "}}}\n",
                encoding="utf-8",
            )
            with patch.object(agent_cli, "_tool_path", return_value="/tmp/opencode"):
                self.assertTrue(agent_cli._opencode_browser_registration(str(home)))

    def test_capability_only_doctor_does_not_require_default_tools(self) -> None:
        args = argparse.Namespace(
            agent_command="doctor",
            agent_doctor_capabilities=["browser"],
            agent_doctor_tools=None,
            json=True,
        )
        with (
            patch.object(agent_cli, "inspect_agent_tools", return_value=[]) as tools,
            patch.object(
                agent_cli,
                "inspect_browser_automation",
                return_value={"capability": "browser", "healthy": True},
            ),
        ):
            self.assertEqual(agent_cli.run_agent_command(args), 0)
        tools.assert_called_once_with([])


if __name__ == "__main__":
    unittest.main()

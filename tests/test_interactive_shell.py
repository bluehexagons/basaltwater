"""Tests for the top-level basaltwater interactive shell."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import call, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from lib.atomic_io import write_json_atomic
from lib.cache import get_cache_path_for_host, load_setup_command, save_setup_command
from lib.config import SetupConfig
from lib.workspace import WORKSPACE_ENV_VAR
from lib.proxmox.hosts import ProxmoxHost
from lib.interactive_shell import InteractiveShell, run_interactive_shell


def _make_shell(commands: list[str]) -> tuple[InteractiveShell, list[str]]:
    inputs = iter(commands)
    output: list[str] = []

    def _input(_prompt: str) -> str:
        try:
            return next(inputs)
        except StopIteration:
            raise EOFError()

    shell = InteractiveShell(input_func=_input, output_func=output.append)
    return shell, output


class TestInteractiveShellDispatch(unittest.TestCase):
    def test_help_prints_command_list(self):
        shell, output = _make_shell(["help", "exit"])
        self.assertEqual(shell.run(), 0)
        joined = "\n".join(output)
        self.assertIn("Available commands", joined)
        self.assertIn("new/setup", joined)
        self.assertIn("proxmox", joined)
        self.assertIn("recall", joined)

    def test_unknown_command_reports_error(self):
        shell, output = _make_shell(["bogus", "exit"])
        self.assertEqual(shell.run(), 0)
        self.assertTrue(any("Unknown command 'bogus'" in line for line in output))

    def test_exit_returns_zero(self):
        shell, _ = _make_shell(["exit"])
        self.assertEqual(shell.run(), 0)

    def test_eof_returns_zero(self):
        shell, _ = _make_shell([])
        self.assertEqual(shell.run(), 0)

    def test_blank_lines_skip(self):
        shell, output = _make_shell(["", "   ", "help", "exit"])
        self.assertEqual(shell.run(), 0)
        self.assertTrue(any("Available commands" in line for line in output))

    @patch("basaltwater.list_configurations")
    def test_list_invokes_list_configurations(self, mock_list):
        shell, _ = _make_shell(["list prod", "exit"])
        shell.run()
        mock_list.assert_called_once_with("prod", json_output=False)

    @patch("basaltwater.list_configurations")
    def test_list_without_pattern_passes_none(self, mock_list):
        shell, _ = _make_shell(["ls", "exit"])
        shell.run()
        mock_list.assert_called_once_with(None, json_output=False)

    @patch("basaltwater.list_configurations")
    def test_list_json_flag_passes_true(self, mock_list):
        shell, _ = _make_shell(["list --json", "exit"])
        shell.run()
        mock_list.assert_called_once_with(None, json_output=True)

    @patch("basaltwater.show_info")
    def test_info_invokes_show_info(self, mock_show):
        shell, _ = _make_shell(["info web", "exit"])
        shell.run()
        mock_show.assert_called_once_with("web", compact=False)

    @patch("basaltwater.show_info")
    def test_info_compact_flag(self, mock_show):
        shell, _ = _make_shell(["info --compact", "exit"])
        shell.run()
        mock_show.assert_called_once_with(None, compact=True)

    @patch("basaltwater.show_command")
    def test_cmd_invokes_show_command(self, mock_show):
        shell, _ = _make_shell(["cmd web", "exit"])
        shell.run()
        mock_show.assert_called_once_with("web")

    @patch("basaltwater.deploy_configurations")
    def test_deploy_requires_pattern(self, mock_deploy):
        shell, output = _make_shell(["deploy", "exit"])
        shell.run()
        mock_deploy.assert_not_called()
        self.assertTrue(any("Usage: deploy" in line for line in output))

    @patch("basaltwater.deploy_configurations")
    def test_deploy_passes_yes_flag(self, mock_deploy):
        shell, _ = _make_shell(["deploy prod --yes", "exit"])
        shell.run()
        mock_deploy.assert_called_once_with("prod", True, False)

    @patch("basaltwater.deploy_configurations")
    def test_deploy_passes_latest_flag(self, mock_deploy):
        shell, _ = _make_shell(["deploy prod --yes --deploy-latest", "exit"])
        shell.run()
        mock_deploy.assert_called_once_with("prod", True, True)

    @patch("basaltwater.remove_configurations")
    def test_remove_passes_short_yes_flag(self, mock_remove):
        shell, _ = _make_shell(["rm web -y", "rm web --retired", "exit"])
        shell.run()
        self.assertEqual([call("web", True, False), call("web", False, True)], mock_remove.call_args_list)

    @patch("lib.proxmox.shell.run_proxmox_shell")
    def test_proxmox_drops_into_proxmox_shell(self, mock_run_shell):
        mock_run_shell.return_value = 0
        shell, _ = _make_shell(["proxmox", "exit"])
        shell.run()
        mock_run_shell.assert_called_once_with(None)

    @patch("lib.proxmox.network.suggest_free_ips", return_value=["10.0.0.51"])
    @patch("lib.cache.save_setup_command")
    @patch("lib.proxmox.hosts.load_proxmox_hosts")
    @patch("lib.cache.load_all_setup_commands")
    def test_new_guides_hosted_workstation_setup(
        self,
        mock_load_templates,
        mock_load_proxmox_hosts,
        mock_save_setup,
        _mock_suggest_free_ips,
    ):
        mock_load_templates.return_value = [
            SetupConfig(
                host="10.0.0.20",
                username="devuser",
                system_type="workstation_dev",
                machine_type="vm",
                friendly_name="old-dev",
                tags=["dev"],
                enable_rdp=True,
                desktop="i3",
                install_node=True,
                install_go=True,
                install_python=True,
                install_data_analysis_tools=True,
                hosted_node="pve1",
                container_memory="8G",
                container_cores=4,
                container_storage=[["root", "40G"]],
                container_base="debian",
            )
        ]
        mock_load_proxmox_hosts.return_value = [
            ProxmoxHost(name="pve1", address="10.0.0.10", user="root")
        ]
        shell, output = _make_shell(
            [
                "new",
                "1",          # template
                "1",          # proxmox host
                "dev-02",     # name
                "10.0.0.51",  # target host
                "",           # machine type default (vm)
                "",           # system type default (workstation_dev)
                "",           # username default
                "",           # tags default
                "",           # desktop default
                "",           # rdp default
                "n",          # skip the combined dev-runtime bundle
                "",           # data-analysis tools default
                "",           # memory default
                "",           # cores default
                "",           # disk default
                "",           # base os default
                "exit",
            ]
        )

        shell.run()

        self.assertTrue(any("verify availability" in line and "10.0.0.51" in line for line in output))
        saved_config = mock_save_setup.call_args.args[0]
        self.assertEqual(saved_config.friendly_name, "dev-02")
        self.assertEqual(saved_config.host, "10.0.0.51")
        self.assertEqual(saved_config.machine_type, "vm")
        self.assertEqual(saved_config.system_type, "workstation_dev")
        self.assertEqual(saved_config.hosted_node, "pve1")
        self.assertEqual(saved_config.container_storage, [["root", "40G"]])
        self.assertFalse(saved_config.install_node)
        self.assertFalse(saved_config.install_go)
        self.assertTrue(saved_config.install_python)
        self.assertTrue(saved_config.install_data_analysis_tools)

    @patch("lib.cache.save_setup_command")
    @patch("lib.proxmox.hosts.load_proxmox_hosts")
    @patch("lib.cache.load_all_setup_commands")
    def test_new_can_skip_proxmox_host_for_server_setup(
        self,
        mock_load_templates,
        mock_load_proxmox_hosts,
        mock_save_setup,
    ):
        mock_load_templates.return_value = []
        mock_load_proxmox_hosts.return_value = [
            ProxmoxHost(name="pve1", address="10.0.0.10", user="root")
        ]
        shell, _ = _make_shell(
            [
                "new",
                "",                  # no proxmox host
                "web-01",            # name
                "10.0.0.80",         # target host
                "1",                 # hardware
                "3",                 # server_web
                "admin",             # username
                "web,prod",          # tags
                "",                  # node default yes
                "y",                 # enable ssl
                "admin@example.com", # ssl email
                "exit",
            ]
        )

        shell.run()

        saved_config = mock_save_setup.call_args.args[0]
        self.assertEqual(saved_config.friendly_name, "web-01")
        self.assertEqual(saved_config.machine_type, "hardware")
        self.assertEqual(saved_config.system_type, "server_web")
        self.assertIsNone(saved_config.hosted_node)
        self.assertTrue(saved_config.install_node)
        self.assertTrue(saved_config.enable_ssl)
        self.assertEqual(saved_config.ssl_email, "admin@example.com")
        self.assertEqual(saved_config.tags, ["web", "prod"])

    def test_recall_rejects_invalid_host(self):
        shell, output = _make_shell(["recall '%bad host'", "exit"])
        shell.run()
        self.assertTrue(any("Invalid IP address or hostname" in line for line in output))

    @patch("lib.reconstruct.run_reconstruct_command", return_value=0)
    def test_reconstruct_passes_compact_flag(self, mock_run):
        shell, _ = _make_shell(["reconstruct --compact", "exit"])
        shell.run()
        mock_run.assert_called_once_with(True)

    def test_workspace_without_arg_prints_default(self):
        shell, output = _make_shell(["workspace", "exit"])
        shell.run()
        self.assertTrue(any("Workspace:" in line for line in output))


class TestRunInteractiveShellEntry(unittest.TestCase):
    @patch("lib.interactive_shell.InteractiveShell.run", return_value=0)
    def test_run_interactive_shell_invokes_shell(self, mock_run):
        self.assertEqual(run_interactive_shell(workspace="/tmp/ws"), 0)
        mock_run.assert_called_once()


class TestInteractiveShellInitFile(unittest.TestCase):
    def test_init_file_commands_run_at_startup(self):
        import tempfile
        from pathlib import Path
        outputs: list[str] = []
        shell = InteractiveShell(
            input_func=lambda _p: (_ for _ in ()).throw(EOFError()),
            output_func=outputs.append,
        )
        with tempfile.NamedTemporaryFile(mode="w", suffix=".rc", delete=False) as f:
            f.write("help\n")
            rc_path = Path(f.name)
        try:
            shell._run_init_file(rc_path)
        finally:
            rc_path.unlink(missing_ok=True)
        self.assertTrue(any("Available commands" in line for line in outputs))

    def test_init_file_skips_comments_and_blank_lines(self):
        import tempfile
        from pathlib import Path
        outputs: list[str] = []
        shell = InteractiveShell(
            input_func=lambda _p: (_ for _ in ()).throw(EOFError()),
            output_func=outputs.append,
        )
        with tempfile.NamedTemporaryFile(mode="w", suffix=".rc", delete=False) as f:
            f.write("# this is a comment\n\n   \n")
            rc_path = Path(f.name)
        try:
            shell._run_init_file(rc_path)
        finally:
            rc_path.unlink(missing_ok=True)
        self.assertEqual(outputs, [])

    def test_init_file_missing_is_silent(self):
        from pathlib import Path
        outputs: list[str] = []
        shell = InteractiveShell(
            input_func=lambda _p: (_ for _ in ()).throw(EOFError()),
            output_func=outputs.append,
        )
        shell._run_init_file(Path("/nonexistent/no/such/file.rc"))
        self.assertEqual(outputs, [])

    def test_init_file_errors_reported_gracefully(self):
        import tempfile
        from pathlib import Path
        outputs: list[str] = []
        shell = InteractiveShell(
            input_func=lambda _p: (_ for _ in ()).throw(EOFError()),
            output_func=outputs.append,
        )
        with tempfile.NamedTemporaryFile(mode="w", suffix=".rc", delete=False) as f:
            f.write("unknown_command_xyz\n")
            rc_path = Path(f.name)
        try:
            shell._run_init_file(rc_path)
        finally:
            rc_path.unlink(missing_ok=True)
        self.assertTrue(any("Init file error" in line for line in outputs))


class TestWorkspacePrompt(unittest.TestCase):
    def test_default_prompt(self) -> None:
        shell = InteractiveShell(
            input_func=lambda _p: (_ for _ in ()).throw(EOFError()),
            output_func=lambda _: None,
        )
        self.assertEqual(shell._make_prompt(), "basaltwater> ")

    def test_workspace_prompt_shows_basename(self) -> None:
        shell = InteractiveShell(
            input_func=lambda _p: (_ for _ in ()).throw(EOFError()),
            output_func=lambda _: None,
        )
        shell.state.workspace = "/home/user/projects/myproject"
        self.assertIn("myproject", shell._make_prompt())
        self.assertIn("[", shell._make_prompt())

    def test_workspace_prompt_after_set(self) -> None:
        shell, _ = _make_shell([])
        shell.state.workspace = "/workspaces/prod"
        self.assertEqual(shell._make_prompt(), "basaltwater[prod]> ")


class TestSavedSetupEdits(unittest.TestCase):
    def setUp(self) -> None:
        workspace = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {WORKSPACE_ENV_VAR: workspace}))
        self.config = SetupConfig(
            host="192.0.2.10", username="admin", system_type="server_lite",
            friendly_name="original", tags=["lab", "shared"],
        )
        save_setup_command(self.config, start_time=10, end_time=20, success=False, operation="patch")
        self.path = Path(get_cache_path_for_host(self.config.host))

    @patch("basaltwater._execute_patch_config", return_value=0)
    def test_new_deploys_only_confirmed_host(self, execute):
        # The existing host also matches a substring search for the new address.
        shell, _ = _make_shell(["", "new-host", "192.0.2.1", "1", "4", "admin", "", "y"])
        shell.dispatch("new")
        self.assertEqual([call.args[0].host for call in execute.call_args_list], ["192.0.2.1"])

    @patch("basaltwater._execute_patch_config", return_value=0)
    def test_new_and_clone_cannot_replace_a_saved_host(self, execute):
        before = self.path.read_bytes()
        for command in ("new", "clone original 192.0.2.10 replica"):
            with self.subTest(command=command):
                shell, _ = _make_shell(["", "replacement", self.config.host, "1", "4", "admin", "", "y"])
                with self.assertRaisesRegex(ValueError, "already exists"):
                    shell.dispatch(command)
                self.assertEqual(self.path.read_bytes(), before)
                execute.assert_not_called()

    def test_clone_creates_a_separate_profile_with_optional_name(self):
        before = self.path.read_bytes()
        shell, _ = _make_shell([])
        for host, name in (("192.0.2.11", "replica"), ("192.0.2.12", "")):
            with self.subTest(host=host):
                shell.dispatch(f"clone 192.0.2.10 {host} {name}")
                clone = load_setup_command(host)
                self.assertEqual(clone.host, host)
                self.assertEqual(clone.friendly_name, name or "original")
                self.assertEqual(clone.tags, self.config.tags)
                self.assertEqual(before, self.path.read_bytes())

    def test_label_edits_preserve_run_status_approvals_and_unrelated_settings(self):
        record = json.loads(self.path.read_text())
        record["software_additions"] = {"apt:example": 30}
        write_json_atomic(str(self.path), record)
        shell, output = _make_shell([])
        shell.dispatch("rename original 'new label'")
        self.assertTrue(any("new label" in line for line in output))
        shell.dispatch("tag 'new label' lab test test")
        self.assertEqual(load_setup_command("test").tags, ["lab", "shared", "test"])
        shell.dispatch("untag shared shared test")
        record["name"] = record["args"]["friendly_name"] = "new label"
        record["tags"] = ["lab"]
        record["args"]["tags"] = "lab"
        self.assertEqual(json.loads(self.path.read_text()), record)
        shell.dispatch("untag lab lab")
        self.assertIsNone(load_setup_command("lab"))
        self.assertIsNone(load_setup_command("new label").tags)
        self.assertNotIn("tags", json.loads(self.path.read_text()))

    def test_ambiguous_reference_does_not_select_the_first_match(self):
        save_setup_command(SetupConfig(host="192.0.2.20", username="admin", system_type="server_lite",
                                       friendly_name="second", tags=["shared"]))
        shell, _ = _make_shell([])
        for command in ("rename shared new", "tag shared extra", "untag shared shared",
                        "clone shared 192.0.2.30"):
            with self.subTest(command=command), self.assertRaisesRegex(ValueError, "Ambiguous"):
                shell.dispatch(command)
        self.assertIsNone(load_setup_command("192.0.2.30"))

    def test_label_edit_rechecks_reference_and_merges_latest_tags(self):
        shell, _ = _make_shell([])
        stale = load_setup_command(self.config.host)
        shell.dispatch("tag original concurrent")
        shell.dispatch("rename original changed")
        with patch("lib.cache.load_unique_setup_reference", return_value=stale):
            with self.assertRaisesRegex(ValueError, "changed"):
                shell.dispatch("tag original obsolete")
            shell.dispatch("tag 192.0.2.10 new")
        updated = load_setup_command("changed")
        self.assertEqual(updated.tags, ["lab", "shared", "concurrent", "new"])

    def test_invalid_arguments_and_unknown_references(self):
        shell, _ = _make_shell([])
        for command in ("rename one", "rename missing name", "untag missing lab",
                        "clone original 'not a valid host'", "tag original one,two"):
            with self.subTest(command=command), self.assertRaises(ValueError):
                shell.dispatch(command)


if __name__ == "__main__":
    unittest.main()

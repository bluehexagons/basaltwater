"""Dry-run isolation tests for the setup transport boundary."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
import shlex
import tempfile
import unittest
from unittest.mock import patch

import basaltwater
from lib.config import SetupConfig
from lib import setup_common


def _config(host: str, **kwargs: object) -> SetupConfig:
    values: dict[str, object] = {
        "host": host,
        "username": "admin",
        "system_type": "server_web",
        "dry_run": True,
    }
    values.update(kwargs)
    return SetupConfig(**values)


class TestControllerHistory(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.directory = Path(workspace.name)
        self.enterContext(patch.dict(os.environ, {"BASALTWATER_WORKSPACE": workspace.name}))
        self.parser, _, _ = basaltwater.create_basaltwater_parser()
        self.host = "192.0.2.21"

    def config(self, *flags):
        args = self.parser.parse_args(["setup", "agent_vm", self.host, "agent", "-t", "UTC", *flags])
        return SetupConfig.from_args(args, args.system_type)

    def test_preview_uses_successful_patch_even_after_failure_and_checkpoint(self):
        from lib.cache import last_successful_setup, save_setup_command

        original = self.config("--codex")
        working = self.config("--claude", "--git-access", "read")
        failed = self.config("--opencode", "--go")
        save_setup_command(original, 10, 15.1, True)
        save_setup_command(working, 10, 15.8, True, operation="patch")
        save_setup_command(original, 16, 17, True, operation="shares")
        save_setup_command(failed, 18, 19, False)
        save_setup_command(failed, checkpoint=True)
        self.assertEqual(last_successful_setup(self.host).end_time, 15.8)
        self.assertIsNone(last_successful_setup("192.0.2.2"))
        before = {p: p.read_bytes() for p in self.directory.glob("*/*.json")}
        with (
            patch("basaltwater.run_remote_setup", return_value=0),
            patch("sys.stdout", new_callable=io.StringIO) as output,
        ):
            args = self.parser.parse_args(["patch", self.host, "agent", "--python", "--dry-run"])
            self.assertEqual(basaltwater.run_patch_command(args), 0, output.getvalue())
            text = output.getvalue()
            self.assertIn("last successful patch", text)
            for change in ("- --agent-tool claude", "+ --agent-tool opencode", "+ --go", "+ --python"):
                self.assertIn(change, text)
            output.seek(0)
            output.truncate()
            args = self.parser.parse_args([*shlex.split(basaltwater.reconstruct_command(working))[1:], "--dry-run"])
            self.assertEqual(basaltwater.run_setup_command(args), 0, output.getvalue())
            self.assertIn("No changes to replayable options", output.getvalue())
        self.assertEqual(before, {p: p.read_bytes() for p in self.directory.glob("*/*.json")})

    def test_command_collection_preserves_quoting_and_hides_private_values(self):
        from lib.cache import save_setup_command
        from lib.setup_preview import setup_changes

        prior = self.config("--codex", "--name", "Dev's workstation", "--tags", "dev")
        prior.notify_specs = [["webhook", "https://notify.example.test/old-private-value"]]
        save_setup_command(prior, 100, 120, True)
        next_config = self.config("--claude", "--tags", "dev")
        next_config.notify_specs = [["webhook", "https://notify.example.test/new-private-value"]]
        save_setup_command(next_config, 121, 122, False)
        changes = setup_changes(prior, next_config)
        self.assertIn("~ --notify (values changed)", changes)
        self.assertNotIn("private-value", str(changes))
        with patch("sys.stdout", new_callable=io.StringIO) as output:
            args = self.parser.parse_args(["cmd", "dev", "--multiline", "--last-success"])
            self.assertEqual(basaltwater._dispatch_command(args, self.parser), 0)
        text = output.getvalue()
        self.assertTrue(text.startswith(f"basaltw setup agent_vm {self.host} agent \\\n  --"))
        self.assertNotIn("private-value", text)
        self.assertIn("REPLACE_WITH_WEBHOOK_URL", text)
        self.assertIn("--agent-tool codex", text)
        saved = SetupConfig.from_dict(prior.host, prior.system_type, prior.to_dict())
        self.assertEqual(shlex.split(text.replace("\\\n", "")), shlex.split(basaltwater.reconstruct_command(saved)))
        self.assertEqual(setup_changes(prior, saved), [])

    def test_missing_and_invalid_history_never_export_a_partial_collection(self):
        from lib.cache import last_successful_setup, save_setup_command
        from lib.setup_preview import print_setup_changes

        self.assertIsNone(last_successful_setup(self.host))
        self.assertFalse((self.directory / "history").exists())
        saved = self.config("--codex")
        save_setup_command(saved, 10, 15, True)
        self.host = "192.0.2.22"
        other = self.config("--claude")
        save_setup_command(other, 15, 16, False)
        with patch("sys.stderr", new_callable=io.StringIO), patch("sys.stdout", new_callable=io.StringIO) as output:
            self.assertEqual(basaltwater.show_command(last_success=True, multiline=True), 1)
            self.assertEqual(output.getvalue(), "")
            path = next((self.directory / "history").glob("*_192.0.2.21_*.json"))
            data = json.loads(path.read_text())
            data["host"] = "wrong.example.test"
            path.write_text(json.dumps(data))
            self.assertEqual(basaltwater.show_command(saved.host, last_success=True), 1)
            print_setup_changes(saved)
            self.assertIn("Cannot compare", output.getvalue())
            self.assertNotIn("wrong.example.test", output.getvalue())


class TestSetupDryRunIsolation(unittest.TestCase):
    def test_controller_previews_show_actual_port_scopes_and_skip_success_receipts(self):
        from lib.cache import save_setup_command

        parser, _, _ = basaltwater.create_basaltwater_parser()
        host = "192.168.1.61"
        args = parser.parse_args([
            "setup", "agent_vm_lite", host, "agent", "--codex", "--timezone", "UTC",
            "--web-interface", "t3code", "--web-interface-lan", "--web-port", "8081",
        ])
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.dict(os.environ, {"BASALTWATER_WORKSPACE": directory}),
            patch("basaltwater.run_remote_setup", return_value=0),
            patch("basaltwater.print_service_access_summary") as access,
            patch("basaltwater.save_setup_command") as save,
            patch("sys.stdout", new_callable=io.StringIO) as output,
        ):
            save_setup_command(SetupConfig.from_args(args, args.system_type))
            args.dry_run = True
            self.assertEqual(basaltwater.run_setup_command(args), 0, output.getvalue())
            change = parser.parse_args(["patch", host, "agent", "--python", "--dry-run"])
            self.assertEqual(basaltwater.run_patch_command(change), 0, output.getvalue())
        text = output.getvalue()
        self.assertIn("Managed web TCP ports (192.168.1.0/24): 8443", text)
        self.assertIn("Managed web TCP ports (global): 8081", text)
        self.assertIn("Codex login: retain or renew on target", text)
        self.assertIn("Setup preview complete", text)
        self.assertIn("Patch preview complete", text)
        self.assertNotIn("Complete!", text)
        self.assertNotIn("System has been updated", text)
        save.assert_not_called()
        access.assert_not_called()

    def test_uninferable_lan_is_rejected_before_provisioning(self) -> None:
        parser, _, _ = basaltwater.create_basaltwater_parser()
        with tempfile.TemporaryDirectory() as directory:
            key = Path(directory, "key")
            key.write_text("fixture")
            key.chmod(0o600)
            key.with_suffix(".pub").write_text("fixture")
            args = parser.parse_args([
                "setup", "server_lite", "203.0.113.10", "buildadmin",
                "--provision-on", "pve.example.test", "--key", str(key),
                "--memory", "4G", "--storage", "root", "vm-pool", "64G",
                "--lan-access", "--access-source", "192.168.1.0/24",
            ])
            with (
                patch.dict(os.environ, {"BASALTWATER_WORKSPACE": directory}),
                patch("lib.config._resolved_lan_networks", return_value=()),
                patch("lib.system_utils.get_local_timezone", return_value="UTC"),
                patch("lib.proxmox.vm.provision_vm") as provision,
                patch.object(basaltwater, "run_remote_setup", return_value=0) as remote_setup,
                patch("sys.stdout", new_callable=io.StringIO) as output,
            ):
                result = basaltwater.run_setup_command(args)

        provision.assert_not_called()
        remote_setup.assert_not_called()
        self.assertEqual(result, 1)
        self.assertIn("could not infer a private target subnet", output.getvalue())

    def test_remote_dry_run_does_not_probe_sudo_over_ssh(self) -> None:
        config = _config(
            "192.168.1.50",
            hosted_node="pve1",
            machine_type="vm",
            ssh_key="/keys/id_ed25519",
        )
        with (
            patch.object(setup_common, "copy_project_files"),
            patch.object(setup_common, "ensure_remote_sudo") as ensure_sudo,
        ):
            result = setup_common.run_remote_setup(config)

        self.assertEqual(result, 0)
        ensure_sudo.assert_not_called()

    def test_local_dry_run_does_not_require_root(self) -> None:
        config = _config("localhost")
        with (
            patch.object(setup_common.os, "geteuid", return_value=1000),
            patch.object(setup_common, "copy_project_files") as copy_files,
        ):
            result = setup_common.run_remote_setup(config)

        self.assertEqual(result, 0)
        copy_files.assert_not_called()

    def test_remote_dry_run_skips_project_file_staging(self) -> None:
        config = _config("192.168.1.50")
        with patch.object(setup_common, "copy_project_files") as copy_files:
            result = setup_common.run_remote_setup(config)

        self.assertEqual(result, 0)
        copy_files.assert_not_called()


if __name__ == "__main__":
    unittest.main()

"""Dry-run isolation tests for the setup transport boundary."""

from __future__ import annotations

import io
import os
from pathlib import Path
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
            patch.object(setup_common, "copy_project_files"),
        ):
            result = setup_common.run_remote_setup(config)

        self.assertEqual(result, 0)


if __name__ == "__main__":
    unittest.main()

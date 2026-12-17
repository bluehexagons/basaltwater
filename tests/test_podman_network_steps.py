"""Exercise the saved pasta policy and its scoped setup changes."""

from __future__ import annotations

from pathlib import Path
import shlex
import tempfile
import unittest
from unittest.mock import patch

from common import podman_network_steps as steps
from lib.arg_parser import create_setup_argument_parser
from lib.cache import merge_setup_configs
from lib.config import SetupConfig


class PodmanNetworkTests(unittest.TestCase):
    def config(self, enabled: bool | None = None) -> SetupConfig:
        return SetupConfig(
            host="vm.example", username="agent", system_type="agent_code_vm",
            podman_ipv4_only=enabled,
        )

    def test_saved_policy_and_remote_arguments_keep_three_states(self) -> None:
        local = create_setup_argument_parser("local")
        remote = create_setup_argument_parser("remote", for_remote=True)
        for flag, expected in ([], None), (["--podman-ipv4-only"], True), (["--no-podman-ipv4-only"], False):
            with self.subTest(flag=flag):
                args = local.parse_args(["vm.example", "agent", "--codex", *flag])
                config = SetupConfig.from_args(args, "agent_code_vm")
                self.assertIs(config.podman_ipv4_only, expected)
                saved = SetupConfig.from_dict(config.host, config.system_type, config.to_dict())
                self.assertIs(saved.podman_ipv4_only, expected)
                replay = remote.parse_args(shlex.split(" ".join(saved.to_remote_args())))
                self.assertIs(replay.podman_ipv4_only, expected)
        self.assertTrue(merge_setup_configs(self.config(True), self.config()).podman_ipv4_only)
        self.assertFalse(merge_setup_configs(self.config(True), self.config(False)).podman_ipv4_only)

    def test_only_reconciles_owned_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / "containers.conf.d"
            target = directory / steps.PODMAN_IPV4_FILENAME
            with patch.object(steps, "PODMAN_CONFIG_DIR", str(directory)):
                steps.configure_podman_ipv4(self.config(False))
                self.assertFalse(directory.exists())
                with patch.object(steps, "is_dry_run", return_value=True):
                    steps.configure_podman_ipv4(self.config(True))
                self.assertFalse(directory.exists())
                steps.configure_podman_ipv4(self.config(True))
                self.assertEqual(target.read_text(), steps.PODMAN_IPV4_CONTENT)
                sibling = directory / "99-operator.conf"
                sibling.write_text("# Operator policy\n")
                steps.configure_podman_ipv4(self.config(True))
                steps.configure_podman_ipv4(self.config(False))
                self.assertFalse(target.exists())
                self.assertEqual(sibling.read_text(), "# Operator policy\n")
                target.symlink_to(sibling)
                with self.assertRaises(ValueError):
                    steps.configure_podman_ipv4(self.config(True))
                self.assertEqual(sibling.read_text(), "# Operator policy\n")
                target.unlink()
                target.write_text("# Operator policy\n")
                with self.assertRaisesRegex(ValueError, "modified Podman policy"):
                    steps.configure_podman_ipv4(self.config(False))

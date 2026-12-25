"""Debian game prerequisites and native observations never touch the host."""

from __future__ import annotations

from contextlib import ExitStack
import io
import json
import os
from pathlib import Path
import shlex
import stat
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from common import game_development_steps as steps
from lib import game_development as development
from lib.agent.readiness import build_agent_readiness_record
from lib.arg_parser import create_setup_argument_parser
from lib.config import SetupConfig
from lib.system_types import get_steps_for_system_type


class GameDevelopmentTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.receipt = self.root / "public-development/game-development.json"
        stack.enter_context(patch.object(steps, "SELECTION_PATH", self.receipt))
        stack.enter_context(patch.object(development, "SELECTION_PATH", self.receipt))
        stack.enter_context(patch.object(steps, "is_dry_run", return_value=False))
        stack.enter_context(patch("sys.stdout", new_callable=io.StringIO))
        self.config = SetupConfig(host="vm.example", username="human", system_type="agent_code_vm",
                                  agent_tools=["codex"], include_desktop=True, install_game_dev=True)

    def test_flag_roundtrips_and_uses_the_debian_builder(self):
        config = SetupConfig.from_dict("vm.example", "agent_code_vm", self.config.to_dict())
        self.assertTrue(config.install_game_dev)
        parser = create_setup_argument_parser("remote", for_remote=True)
        restored = parser.parse_args(shlex.split(" ".join(config.to_remote_args())))
        self.assertTrue(restored.install_game_dev)
        self.assertIn("--game-dev", config.to_setup_command())
        functions = [function for _, function in get_steps_for_system_type(config)]
        self.assertIn(steps.install_game_development, functions)
        config.install_game_dev = False
        self.assertNotIn(steps.install_game_development, [function for _, function in get_steps_for_system_type(config)])
        self.assertIn(steps.record_game_development_selection, [function for _, function in get_steps_for_system_type(config)])
        for profile in ("server_wsl", "server_proxmox", "custom_steps"):
            with self.assertRaises(ValueError):
                SetupConfig(host="vm.example", username="human", system_type=profile, install_game_dev=True)
        self.assertFalse(any("sdl" in package for package in development.DEBIAN_GAME_PACKAGES))
        for package in ("libgtk-3-bin", "libnss3", "libgbm-dev", "libharfbuzz-dev", "libpng-dev", "xvfb",
                        "xauth", "cmake", "glslang-tools"):
            self.assertIn(package, development.DEBIAN_GAME_PACKAGES)

    def test_missing_packages_install_without_downloads_or_project_execution(self):
        missing = {"libgtk-3-bin", "cmake"}
        with patch.object(steps, "missing_packages", side_effect=lambda pkgs: [p for p in pkgs if p in missing]), \
                patch.object(steps, "run", side_effect=lambda *_args, **_kwargs: missing.clear() or subprocess.CompletedProcess([], 0)) as run:
            steps.install_game_development(self.config)
        command = run.call_args.args[0]
        self.assertIn("install", command)
        self.assertEqual(command[-2:], ["cmake", "libgtk-3-bin"])
        self.assertIn("--no-install-recommends", command)
        self.assertIn("--no-remove", command)
        self.assertNotIn("update", command)
        self.assertEqual(run.call_args.kwargs["env"]["DEBIAN_FRONTEND"], "noninteractive")
        self.assertEqual(json.loads(self.receipt.read_text()), {"schema_version": 1, "selected": True})
        self.assertEqual(self.receipt.stat().st_mode & 0o777, 0o644)

    def test_newer_dbus_runtime_does_not_require_matching_gtk_development_stack(self):
        # Stable GTK headers transitively select libdbus-1-dev at the stable
        # version. Its exact runtime dependency cannot match the already newer
        # D-Bus installed alongside XRDP; the runtime-only request avoids it.
        installed = {"libdbus-1-3": "1.16.2-5+b1"}

        def install(command, **_options):
            if "libgtk-3-dev" in command:
                return subprocess.CompletedProcess(command, 100)
            for package in development.DEBIAN_GAME_PACKAGES:
                installed[package] = "fixture"
            return subprocess.CompletedProcess(command, 0)

        with patch.object(steps, "missing_packages", side_effect=lambda pkgs: [p for p in pkgs if p not in installed]), \
                patch.object(steps, "run", side_effect=install):
            steps.install_game_development(self.config)
        self.assertEqual(installed["libdbus-1-3"], "1.16.2-5+b1")
        self.assertTrue(json.loads(self.receipt.read_text())["selected"])

    def test_incomplete_install_preserves_prior_selection_even_with_success_exit(self):
        self.receipt.parent.mkdir()
        self.receipt.write_text('{"schema_version":1,"selected":false}')
        before = self.receipt.read_bytes()
        with patch.object(steps, "missing_packages", side_effect=lambda pkgs: [p for p in pkgs if p == "cmake"]), \
                patch.object(steps, "run", return_value=subprocess.CompletedProcess([], 0)), \
                self.assertRaisesRegex(RuntimeError, "failed to install: cmake"):
            steps.install_game_development(self.config)
        self.assertEqual(self.receipt.read_bytes(), before)

    def test_existing_packages_need_no_apt_and_deselection_keeps_packages(self):
        with patch.object(steps, "missing_packages", return_value=[]) as probe, patch.object(steps, "run") as run:
            steps.install_game_development(self.config)
            with patch.object(steps, "write_json_atomic") as rewrite:
                steps.record_game_development_selection(self.config)
            rewrite.assert_not_called()
            self.config.install_game_dev = False
            steps.record_game_development_selection(self.config)
        probe.assert_called_once_with(development.DEBIAN_GAME_PACKAGES)
        run.assert_not_called()
        self.assertFalse(json.loads(self.receipt.read_text())["selected"])

    def test_failures_and_dry_runs_do_not_claim_success(self):
        with patch.object(steps, "missing_packages", side_effect=lambda pkgs: list(pkgs)), \
                patch.object(steps, "run", return_value=subprocess.CompletedProcess([], 1)), \
                self.assertRaisesRegex(RuntimeError, "failed to install"):
            steps.install_game_development(self.config)
        self.assertFalse(self.receipt.exists())
        self.config.dry_run = True
        with patch.object(steps, "run") as run:
            steps.install_game_development(self.config)
            steps.record_game_development_selection(self.config)
        run.assert_not_called()
        self.assertFalse(self.receipt.exists())

    def test_receipt_validation_is_explicit_and_no_selection_is_inferred(self):
        self.assertFalse(development.game_development_selected())
        self.receipt.parent.mkdir()
        self.receipt.write_text('{"schema_version":1,"selected":true}')
        metadata = SimpleNamespace(st_mode=stat.S_IFREG | 0o644, st_uid=0)
        with patch.object(Path, "lstat", return_value=metadata):
            self.assertTrue(development.game_development_selected())
            self.receipt.write_text('{"schema_version":2,"selected":true}')
            self.assertIsNone(development.game_development_selected())
        metadata.st_mode = stat.S_IFLNK | 0o777
        with patch.object(Path, "lstat", return_value=metadata):
            self.assertIsNone(development.game_development_selected())

    def test_selection_remains_readable_with_a_private_runtime_directory_and_umask(self):
        private = self.root / "private-runtime"
        private.mkdir(mode=0o700)
        previous_umask = os.umask(0o077)
        try:
            steps.record_game_development_selection(self.config)
        finally:
            os.umask(previous_umask)
        self.assertEqual(private.stat().st_mode & 0o777, 0o700)
        self.assertEqual(self.receipt.parent.stat().st_mode & 0o777, 0o755)
        self.assertEqual(self.receipt.stat().st_mode & 0o777, 0o644)
        metadata = SimpleNamespace(st_mode=stat.S_IFREG | 0o644, st_uid=0)
        with patch.object(Path, "lstat", return_value=metadata):
            self.assertTrue(development.game_development_selected())

    def test_unsafe_selection_paths_are_not_overwritten(self):
        outside = self.root / "outside"
        outside.mkdir()
        self.receipt.parent.symlink_to(outside, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "Unsafe"):
            steps.record_game_development_selection(self.config)
        self.assertFalse((outside / self.receipt.name).exists())
        self.receipt.parent.unlink()
        self.receipt.parent.mkdir()
        self.receipt.mkdir()
        with self.assertRaisesRegex(ValueError, "Unsafe"):
            steps.record_game_development_selection(self.config)

    def test_native_inventory_distinguishes_project_bootstrap_from_broken_host(self):
        def probe(command, **options):
            self.assertEqual(command[:2], ["/usr/bin/pkg-config", "--modversion"])
            self.assertEqual(options["cwd"], "/")
            self.assertNotIn("HOME", options["env"])
            self.assertNotIn("NODE_OPTIONS", options["env"])
            if command[-1] in development.SOURCE_MODULES:
                return subprocess.CompletedProcess(command, 1, "", "missing")
            return subprocess.CompletedProcess(command, 0, "1.2.3\n", "")

        with patch.object(development.shutil, "which", return_value="/usr/bin/pkg-config"), \
                patch.object(development.subprocess, "run", side_effect=probe) as run:
            result = development.inspect_native_development(selected=True)
        self.assertTrue(result["healthy"])
        self.assertEqual(set(result["project_bootstrap_required"]), development.SOURCE_MODULES)
        self.assertIn("sdl3-mixer", result["project_bootstrap_required"])
        self.assertEqual(run.call_count, len(development.NATIVE_MODULES))
        with patch.object(development.shutil, "which", return_value=None), patch.object(development.subprocess, "run") as run:
            selected = development.inspect_native_development(selected=True)
            optional = development.inspect_native_development(selected=False)
        self.assertFalse(selected["healthy"])
        self.assertIn("native_command_missing", selected["issues"])
        self.assertIn("native_module_missing", selected["issues"])
        self.assertTrue(optional["healthy"])
        self.assertFalse(optional["installed"])
        run.assert_not_called()

    def test_native_readiness_record_omits_unrecognized_names_and_paths(self):
        record = build_agent_readiness_record([], [{
            "capability": "development", "healthy": False, "installed": True,
            "issues": ["native_command_missing", "/secret"],
            "toolchains": {"native": {
                "installed": "/secret", "selected": "/secret", "healthy": "/secret",
                "commands": {"cmake": False, "cc": "/secret", "private": "/secret"},
                "modules": {"sdl3": "3.4.14", "glew": "/secret", "private": "/secret"},
                "project_bootstrap_required": ["sdl3-image", "/secret"],
            }},
        }], trigger="manual")
        native = record["capabilities"][0]["toolchains"]["native"]
        self.assertFalse(native["installed"])
        self.assertFalse(native["healthy"])
        self.assertIsNone(native["selected"])
        self.assertEqual(native["commands"], {"cmake": False})
        self.assertEqual(native["modules"], {"sdl3": "3.4.14"})
        self.assertEqual(native["project_bootstrap_required"], ["sdl3-image"])
        self.assertNotIn("/secret", json.dumps(record))


if __name__ == "__main__":
    unittest.main()
